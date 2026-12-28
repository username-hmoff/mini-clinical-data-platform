"""Ask "how many patients...?" without ever seeing a patient.

    python query.py --question           the hackathon's research question
    python query.py --diagnosis diabetes --drug metformin --lab "4548-4 above 5.7" --lab-after-drug --min-age 18
    python query.py --list drug          what you can ask about

Repeat --diagnosis, --drug or --lab to require several. You can only choose filters: there is no way to send
SQL or to ask for a list of patients. The search page (app.py) uses these same functions.
"""
import argparse
import math
import re
import sys
from pathlib import Path

import duckdb

import find

DATABASE = Path(__file__).resolve().parent / "out" / "clinic.duckdb"
SMALLEST = 10  # counts below this are refused
REFUSED = f"Fewer than {SMALLEST} patients match, or none do. The exact number is never shown."
RESEARCH_QUESTION = {"diagnosis": ["44054006"], "drug": ["metformin"], "lab": ["4548-4 above 5.7"],
                     "lab_after_drug": True, "min_age": 18, "age_at": "drug"}
COMPARE = {"above": ">", "at least": ">=", "below": "<", "at most": "<="}
AGE_GROUPS = [(0, 17), (18, 39), (40, 64), (65, 90)]  # 90 means 90 or over


class BadQuestion(ValueError):
    """The filters do not make sense. The message is safe to show."""


# ---------------------------------------------------------------- what can be asked about

def codes(db, kind):
    """What can be asked about. Anything seen in fewer than 10 patients is left out."""
    source = {"diagnosis": "SELECT code, any_value(name) AS name, NULL AS unit, count(DISTINCT pid) AS patients "
                           "FROM conditions GROUP BY code",
              "lab": "SELECT code, any_value(name) AS name, any_value(unit) AS unit, count(DISTINCT pid) AS patients "
                     "FROM observations GROUP BY code",
              "drug": "SELECT d AS code, d AS name, NULL AS unit, count(DISTINCT pid) AS patients FROM "
                      "(SELECT pid, unnest(string_split(drug, ' + ')) AS d FROM medications) GROUP BY d"}.get(kind)
    if not source:
        raise BadQuestion("Choose one of: diagnosis, drug, lab")
    rows = db.execute(f"SELECT * FROM ({source}) WHERE patients >= {SMALLEST} ORDER BY patients DESC, name").fetchall()
    # A unit written only in {braces} is a label, such as {score}, not a real unit.
    return [{"code": c, "name": n, "unit": None if re.fullmatch(r"\{.*\}", u or "") else u, "patients": p} for c, n, u, p in rows]


def recognise(options, kind, text):
    """The option with exactly this code or name. Anything else is an error, never a silent zero."""
    wanted = text.strip().lower()
    found = [o for o in options if wanted in (o["code"].lower(), o["name"].lower())] or \
            [o for o in options if wanted == find.plain_name(o["name"])]
    if len(found) == 1:
        return found[0]
    if found:
        raise BadQuestion(f'"{text}" is the name of several items. Use a code: '
                          + "; ".join(f"{o['code']} ({o['name']})" for o in found))
    ideas = "; ".join(f"{o['name']} ({o['code']})" for o in find.suggest(options, kind, text))
    # A rare item and one that does not exist get the same message, so it gives nothing away.
    raise BadQuestion(f'"{text}" is not a name or code in this data, or fewer than {SMALLEST} patients have it.'
                      + (f" Did you mean: {ideas}?" if ideas else ""))


def read_lab(text):
    """Split "4548-4 above 5.7" into the test and its limits. A limit is optional, and there can be two."""
    pattern = rf" ({'|'.join(COMPARE)}) (\S+)"
    limits = re.findall(pattern, text)
    try:
        limits = [(word, float(number)) for word, number in limits]
    except ValueError:
        limits = [("above", math.nan)]
    if not all(math.isfinite(number) for _, number in limits):
        raise BadQuestion("A test limit must be an ordinary number, like: 4548-4 above 5.7")
    return re.sub(pattern, "", text), limits


def understand(db, diagnosis=(), drug=(), lab=(), lab_after_drug=False, min_age=None, max_age=None, age_at=None, sex=None):
    """Check the filters and swap words for codes. Returns the finished question."""
    if not (diagnosis or drug or lab or sex):
        raise BadQuestion("Choose at least one disease, drug, lab test or sex")
    if sex not in (None, "F", "M"):
        raise BadQuestion("Sex is F or M")
    if lab_after_drug and not (lab and drug):
        raise BadQuestion("Tests after starting a drug need both a lab test and a drug")
    chosen = {"drug": drug, "lab": lab, "diagnosis": diagnosis}
    # age_at becomes part of the SQL, so it is always checked against these three words, even with no age limit.
    if age_at is not None and not chosen.get(age_at):
        raise BadQuestion("Age can be counted at a drug, lab or diagnosis that is part of the question")
    age_at = age_at or next((kind for kind in chosen if chosen[kind]), None)
    if min_age is not None or max_age is not None:
        if not age_at:
            raise BadQuestion("Age is counted at a diagnosis, first dose or lab test, so add one of those")
        if any(a is not None and not (isinstance(a, int) and 0 <= a <= 90) for a in (min_age, max_age)) or max_age == 90:
            raise BadQuestion("Ages run from 0 to 89. Everyone aged 90 or over is one group (from 90, to blank)")
        if None not in (min_age, max_age) and min_age > max_age:
            raise BadQuestion("The first age must not be higher than the second")
    return {"diagnosis": [recognise(codes(db, "diagnosis"), "diagnosis", t) for t in diagnosis],
            "drug": [recognise(codes(db, "drug"), "drug", t) for t in drug],
            "lab": [(recognise(codes(db, "lab"), "lab", name), limits) for name, limits in map(read_lab, lab)],
            "after": lab_after_drug, "min_age": min_age, "max_age": max_age, "age_at": age_at, "sex": sex}


# ---------------------------------------------------------------- count

def _matching(db, q):
    """(sex, age) of every matching patient. Private: only count_patients may use it, after the size check.

    Each filter becomes a small table with one row per patient, and a patient must be in all of them.
    """
    tables, values = [], []
    for n, option in enumerate(q["diagnosis"]):
        tables.append((f"diagnosis{n}", "SELECT pid, min(age_at_start) AS age FROM conditions WHERE code = ? GROUP BY pid"))
        values.append(option["code"])
    for n, option in enumerate(q["drug"]):
        tables.append((f"drug{n}", "SELECT pid, min(age_at_start) AS age, min(start_date) AS started FROM medications "
                                   "WHERE list_contains(string_split(drug, ' + '), ?) GROUP BY pid"))
        values.append(option["code"])
    low, high = q["min_age"] or 0, 90 if q["max_age"] is None else q["max_age"]
    for n, (option, limits) in enumerate(q["lab"]):  # every limit must hold for the same test result
        test = ["o.code = ?"] + [f"o.value {COMPARE[word]} ?" for word, _ in limits]
        values += [option["code"]] + [number for _, number in limits]
        if q["after"]:
            test.append("o.date > (SELECT started FROM drug0 WHERE drug0.pid = o.pid)")  # a later day, never the same day
        if q["age_at"] == "lab" and n == 0:
            test.append(f"o.age BETWEEN {int(low)} AND {int(high)}")
        tables.append((f"lab{n}", f"SELECT pid, min(age) AS age FROM observations o WHERE {' AND '.join(test)} GROUP BY pid"))
    age = f"{q['age_at']}0.age" if q["age_at"] else "NULL"
    where = [f"{age} BETWEEN {int(low)} AND {int(high)}"] if q["age_at"] else []
    if q["sex"]:
        where.append("p.sex = ?")
        values.append(q["sex"])
    return db.execute(("WITH " + ", ".join(f"{name} AS ({sql})" for name, sql in tables) if tables else "")
                      + f" SELECT p.sex, {age} FROM patients p " + " ".join(f"JOIN {name} USING (pid)" for name, _ in tables)
                      + (" WHERE " + " AND ".join(where) if where else ""), values).fetchall()


def age_words(low, high):
    if low == high < 90:
        return str(low)
    return f"{low} or over" if high >= 90 else f"{high} or under" if low == 0 else f"{low} to {high}"


def summarise(rows, q):
    """Split the group by sex and by age, but never show a part smaller than 10.

    A hidden part could be worked out from the total, so a small age group joins its neighbour and
    a split that still has a small part is left out completely.
    """
    summary = {}
    sexes = [(name, sum(sex == letter for sex, _ in rows)) for letter, name in (("F", "Female"), ("M", "Male"))]
    unknown = len(rows) - sum(n for _, n in sexes)
    if unknown:
        sexes.append(("Not recorded", unknown))
    if not q["sex"] and all(n >= SMALLEST for _, n in sexes):
        summary["Sex"] = sexes
    if q["age_at"]:
        low, high = q["min_age"] or 0, 90 if q["max_age"] is None else q["max_age"]
        groups = [(max(a, low), min(b, high)) for a, b in AGE_GROUPS if a <= high and b >= low]
        groups = [[a, b, sum(a <= age <= b for _, age in rows)] for a, b in groups]
        while len(groups) > 1 and min(g[2] for g in groups) < SMALLEST:
            i = min(range(len(groups)), key=lambda i: groups[i][2])  # the smallest group...
            j = min((k for k in (i - 1, i + 1) if 0 <= k < len(groups)), key=lambda k: groups[k][2])  # ...and its smaller neighbour
            first, second = sorted((i, j))
            groups[first:second + 1] = [[groups[first][0], groups[second][1], groups[first][2] + groups[second][2]]]
        if len(groups) > 1:
            summary["Age"] = [(age_words(a, b), n) for a, b, n in groups]
    return summary


def describe(q):
    """The question in words, so the reader can see what was really counted."""
    both = lambda items: " and ".join(items)
    text = {"F": "female patients", "M": "male patients", None: "patients"}[q["sex"]]
    if q["diagnosis"]:
        text += " with " + both(find.plain_name(o["name"]) for o in q["diagnosis"])
    if q["drug"]:
        text += " who took " + both(o["name"] for o in q["drug"])
    if q["lab"]:
        unit = lambda o: "" if not o["unit"] else "%" if o["unit"] == "%" else " " + o["unit"]
        tests = both(" ".join([o["name"]] + [both(f"{word} {n:g}{unit(o)}" for word, n in limits)]).strip() for o, limits in q["lab"])
        text += (" and" if q["drug"] else " who") + f" had {tests}"
        text += f" on a later day than their first {q['drug'][0]['name']}" if q["after"] else ""
    if q["min_age"] is not None or q["max_age"] is not None:
        moment = {"drug": lambda: f"when they first took {q['drug'][0]['name']}", "lab": lambda: f"at the {q['lab'][0][0]['name']} test",
                  "diagnosis": lambda: f"when {find.plain_name(q['diagnosis'][0]['name'])} was first recorded"}[q["age_at"]]()
        text += f", aged {age_words(q['min_age'] or 0, 90 if q['max_age'] is None else q['max_age'])} {moment}"
    return text


def count_patients(db, **filters):
    """The only way out: a count of 10 or more, or a refusal that is the same for 0 and for 9."""
    q = understand(db, **filters)
    rows = _matching(db, q)
    if len(rows) < SMALLEST:
        return {"question": describe(q), "refused": REFUSED}
    return {"question": describe(q), "count": len(rows), "summary": summarise(rows, q)}


# ---------------------------------------------------------------- command line

def open_clean(path=DATABASE):
    if not Path(path).is_file():
        sys.exit("No clean data yet. Run: python pipeline.py --data <folder>")
    # Read-only, and not allowed to touch any other file on this computer.
    return duckdb.connect(str(path), read_only=True, config={"enable_external_access": "false"})


def main():
    p = argparse.ArgumentParser(description="Count patients without showing any of them.")
    p.add_argument("--db", default=DATABASE)
    p.add_argument("--question", action="store_true", help="answer the hackathon's research question")
    p.add_argument("--list", choices=["diagnosis", "drug", "lab"], help="show what can be asked about")
    p.add_argument("--diagnosis", action="append", default=[], help="name or SNOMED code")
    p.add_argument("--drug", action="append", default=[], help="generic name")
    p.add_argument("--lab", action="append", default=[], help='name or LOINC code, with a limit if you want: "4548-4 above 5.7"')
    p.add_argument("--lab-after-drug", action="store_true", help="only tests on a later day than the first dose of the first drug")
    p.add_argument("--min-age", type=int)
    p.add_argument("--max-age", type=int)
    p.add_argument("--age-at", choices=["drug", "lab", "diagnosis"], help="when the age is taken")
    p.add_argument("--sex", choices=["F", "M"])
    args = vars(p.parse_args())
    db, question, kind = open_clean(args.pop("db")), args.pop("question"), args.pop("list")
    try:
        if kind:
            for row in codes(db, kind):
                print(f"{row['code']:<18} {row['patients']:>6,}  {row['name']}" + (f" ({row['unit']})" if row["unit"] else ""))
            return
        answer = count_patients(db, **(RESEARCH_QUESTION if question else args))
    except BadQuestion as problem:
        sys.exit(f"Cannot answer: {problem}")
    print(answer.get("refused") or f"{answer['count']:,} patients")
    print(f"Question: {answer['question']}")
    for title, groups in answer.get("summary", {}).items():
        print(f"{title}: " + ", ".join(f"{name} {n:,}" for name, n in groups))


if __name__ == "__main__":
    main()
