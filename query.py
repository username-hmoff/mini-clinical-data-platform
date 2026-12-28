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
from collections import Counter
from pathlib import Path

import duckdb

import find

DATABASE = Path(__file__).resolve().parent / "out" / "clinic.duckdb"
SMALLEST = 10  # counts below this are refused
MOST_FILTERS = 20  # hundreds of filters would keep the computer busy for minutes
REFUSED = f"Fewer than {SMALLEST} patients match, or none do. The exact number is never shown."
ONE_SEX = f"At least one group in the split by sex has fewer than {SMALLEST} patients, so no number for one sex is shown."
EARLIER_TESTS = f"Counting earlier tests too adds fewer than {SMALLEST} patients, so only tests after the first dose can be counted."
RESEARCH_QUESTION = {"diagnosis": ["44054006"], "drug": ["metformin"], "lab": ["4548-4 above 5.7"],
                     "lab_after_drug": True, "min_age": 18, "age_at": "drug"}
COMPARE = {"above": ">", "at least": ">=", "below": "<", "at most": "<="}
AGE_GROUPS = [(0, 17), (18, 39), (40, 64), (65, 90)]  # 90 means 90 or over


class BadQuestion(ValueError):
    """The filters do not make sense. The message is safe to show."""


# ---------------------------------------------------------------- what can be asked about

def codes(db, kind):
    """What can be asked about. Anything seen in fewer than 10 patients is left out."""
    if kind not in ("diagnosis", "drug", "lab"):
        raise BadQuestion("Choose one of: diagnosis, drug, lab")
    rows = db.execute("SELECT code, name, unit, patients FROM can_ask WHERE kind = ? AND patients >= ? ORDER BY patients DESC, name",
                      [kind, SMALLEST]).fetchall()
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
    ideas = "; ".join(o["name"] if o["name"] == o["code"] else f"{o['name']} ({o['code']})" for o in find.suggest(options, kind, text))
    # A rare item and one that does not exist get the same message, so it gives nothing away.
    raise BadQuestion(f'"{text}" is not a name or code in this data, or fewer than {SMALLEST} patients have it.'
                      + (f" Limits are written with: {', '.join(COMPARE)}." if kind == "lab" else "")
                      + (f" Did you mean: {ideas}?" if ideas else ""))


def read_lab(text):
    """Split "4548-4 above 5.7" into the test and its limits. A limit is optional, and there can be two."""
    pattern = rf"(?i) ({'|'.join(COMPARE)}) (\S+)"
    limits = re.findall(pattern, text)
    try:
        limits = [(word.lower(), float(number)) for word, number in limits]
    except ValueError:
        limits = [("above", math.nan)]
    if not all(math.isfinite(number) for _, number in limits):
        raise BadQuestion("A test limit must be an ordinary number, like: 4548-4 above 5.7")
    return re.sub(pattern, "", text), limits


def understand(db, diagnosis=(), drug=(), lab=(), lab_after_drug=False, min_age=None, max_age=None, age_at=None, sex=None):
    """Check the filters and swap words for codes. Returns the finished question."""
    if not (diagnosis or drug or lab or sex):
        raise BadQuestion("Choose at least one disease, drug, lab test or sex")
    if len(diagnosis) + len(drug) + len(lab) > MOST_FILTERS:
        raise BadQuestion(f"Choose at most {MOST_FILTERS} diseases, drugs and lab tests in one question")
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
            "after": lab_after_drug, "age_at": age_at, "sex": sex, "age_asked": min_age is not None or max_age is not None,
            "from_age": min_age or 0, "to_age": 90 if max_age is None else max_age}  # 90 means 90 or over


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
    ages = f"BETWEEN {int(q['from_age'])} AND {int(q['to_age'])}"
    for n, (option, limits) in enumerate(q["lab"]):  # every limit must hold for the same test result
        test = ["o.code = ?"] + [f"o.value {COMPARE[word]} ?" for word, _ in limits]
        values += [option["code"]] + [number for _, number in limits]
        if q["after"]:
            test.append("o.date > (SELECT started FROM drug0 WHERE drug0.pid = o.pid)")  # a later day, never the same day
        if q["age_at"] == "lab" and n == 0:
            test.append(f"o.age {ages}")
        tables.append((f"lab{n}", f"SELECT pid, min(age) AS age FROM observations o WHERE {' AND '.join(test)} GROUP BY pid"))
    age = f"{q['age_at']}0.age" if q["age_at"] else "NULL"  # drug0 is the first drug asked for, lab0 the first test
    where = [f"{age} {ages}"] if q["age_at"] else []
    if q["sex"]:
        where.append("p.sex = ?")
        values.append(q["sex"])
    sql = f"SELECT p.sex, {age} FROM patients p"
    for name, _ in tables:
        sql += f" JOIN {name} USING (pid)"
    if tables:
        sql = "WITH " + ", ".join(f"{name} AS ({table})" for name, table in tables) + " " + sql
    if where:
        sql += " WHERE " + " AND ".join(where)
    return db.execute(sql, values).fetchall()


def age_words(low, high):
    if low == high < 90:
        return str(low)
    return f"{low} or over" if high >= 90 else f"{high} or under" if low == 0 else f"{low} to {high}"


def split_by_sex(rows):
    """The groups by sex, or None if any of them is too small to show."""
    groups = [(name, sum(sex == letter for sex, _ in rows)) for letter, name in (("F", "Female"), ("M", "Male"))]
    unknown = len(rows) - sum(n for _, n in groups)
    if unknown:
        groups.append(("Not recorded", unknown))
    return groups if all(n >= SMALLEST for _, n in groups) else None


def summarise(rows, q):
    """Split the group by sex and by age, but never show a part smaller than 10.

    A hidden part could be worked out from the total, so a small age group joins its neighbour and
    a split that still has a small part is left out completely.
    """
    if q["sex"]:  # an age split for the men, next to the one for everyone, would show the women in each age group
        return {}
    summary = {}
    if split_by_sex(rows):
        summary["Sex"] = split_by_sex(rows)
    if q["age_at"]:
        low, high = q["from_age"], q["to_age"]
        groups = [(max(a, low), min(b, high)) for a, b in AGE_GROUPS if a <= high and b >= low]
        groups = [[a, b, sum(a <= age <= b for _, age in rows)] for a, b in groups]
        while len(groups) > 1 and min(n for _, _, n in groups) < SMALLEST:
            sizes = [n for _, _, n in groups]
            i = sizes.index(min(sizes))  # the smallest group joins its smaller neighbour
            if i == len(groups) - 1 or i > 0 and sizes[i - 1] <= sizes[i + 1]:
                i -= 1  # the neighbour is on the left, so the pair starts there
            (a, _, n), (_, b, m) = groups[i], groups[i + 1]
            groups[i:i + 2] = [[a, b, n + m]]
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
        tests = []
        for o, limits in q["lab"]:
            unit = "%" if o["unit"] == "%" else f" {o['unit'] or ''}".rstrip()
            tests.append(f"{o['name']} {both(f'{word} {n:g}{unit}' for word, n in limits)}".strip())
        text += (" and" if q["drug"] else " who") + f" had {both(tests)}"
        text += f" on a later day than their first {q['drug'][0]['name']}" if q["after"] else ""
    if q["age_asked"]:
        text += f", aged {age_words(q['from_age'], q['to_age'])} "
        if q["age_at"] == "drug":
            text += f"when they first took {q['drug'][0]['name']}"
        elif q["age_at"] == "lab":
            text += f"at the {q['lab'][0][0]['name']} test"
        else:
            text += f"when {find.plain_name(q['diagnosis'][0]['name'])} was first recorded"
    return text


def count_patients(db, **filters):
    """The only way out: a count of 10 or more, or a refusal that is the same for 0 and for 9."""
    q = understand(db, **filters)
    # Everyone minus the women is the men. So one sex is shown only when the whole split could be shown.
    # The reply never says which group is small: "the men are fine" would point to the women, or to those with no sex recorded.
    if q["sex"] and not split_by_sex(_matching(db, {**q, "sex": None})):
        return {"question": describe(q), "refused": ONE_SEX}
    rows = _matching(db, q)
    if len(rows) < SMALLEST:
        return {"question": describe(q), "refused": REFUSED}
    summary = summarise(rows, q)
    # The same question with only later tests may differ by a few people. Subtracting the two would show them.
    if q["drug"] and q["lab"] and not q["after"]:
        everyone, later = (_matching(db, {**q, "sex": None, "after": after}) for after in (False, True))
        added = Counter(sex for sex, _ in everyone) - Counter(sex for sex, _ in later)
        if any(0 < n < SMALLEST for n in added.values()):
            return {"question": describe(q), "refused": EARLIER_TESTS}
        if added:
            summary.pop("Age", None)  # one age group could still differ by a few
    return {"question": describe(q), "count": len(rows), "summary": summary}


# ---------------------------------------------------------------- command line

def open_clean(path=DATABASE):
    if not Path(path).is_file():
        sys.exit("No clean data yet. Run: python pipeline.py --data <folder>")
    # Read-only, and not allowed to touch any other file on this computer.
    try:
        return duckdb.connect(str(path), read_only=True, config={"enable_external_access": "false"})
    except duckdb.Error:
        sys.exit(f"{path} cannot be opened. It must be the clinic.duckdb file that pipeline.py made, and not be in use by pipeline.py")


def main():
    sys.stdout.reconfigure(errors="replace")  # some windows cannot print every letter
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
