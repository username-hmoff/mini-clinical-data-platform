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
MOST_FILTERS = 20  # hundreds of filters would keep the computer busy for minutes
REFUSED = f"Fewer than {SMALLEST} patients match, or none do. The exact number is never shown."
ONE_SEX = f"At least one group in the split by sex has fewer than {SMALLEST} patients, so no number for one sex is shown."
CHECK_DATA = "The cleaning report has warnings about this data, so this answer may be wrong. Ask the data staff to check report.md."
AGE_RANGE = f"No number is shown, because subtracting it from the count for more ages could reveal a group under {SMALLEST}. Try other ages."
EARLIER_TESTS = (f"No number is shown, because subtracting the count of later tests from it could reveal a group under {SMALLEST}. "
                 "Count only tests after the first dose instead.")
RESEARCH_QUESTION = {"diagnosis": ["44054006"], "drug": ["metformin"], "lab": ["4548-4 above 5.7"],
                     "lab_after_drug": True, "min_age": 18}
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


def understand(db, diagnosis=(), drug=(), lab=(), lab_after_drug=False, min_age=None, max_age=None, sex=None):
    """Check the filters and swap words for codes. Returns the finished question."""
    if not (diagnosis or drug or lab):  # sex alone would give the exact number of patients: women plus men
        raise BadQuestion("Choose at least one disease, drug or lab test")
    if len(diagnosis) + len(drug) + len(lab) > MOST_FILTERS:
        raise BadQuestion(f"Choose at most {MOST_FILTERS} diseases, drugs and lab tests in one question")
    if sex not in (None, "F", "M"):
        raise BadQuestion("Sex is F or M")
    if lab_after_drug and not (lab and drug):
        raise BadQuestion("Tests after starting a drug need both a lab test and a drug")
    # Age is taken at the drug, else at the lab test, else at the disease. With a choice, 66 could become 65 and point to one person.
    age_at = "drug" if drug else "lab" if lab else "diagnosis"
    if min_age is not None or max_age is not None:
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
    # With two drugs, what counts is the day the patient had started both. So the order they are typed in cannot change the answer.
    latest = lambda kind, column: "greatest(" + ", ".join(f"{kind}{n}.{column}" for n in range(len(q[kind]))) + ")"
    if q["after"]:
        tables.append(("dosed", f"SELECT pid, {latest('drug', 'started')} AS day FROM drug0"
                                + "".join(f" JOIN drug{n} USING (pid)" for n in range(1, len(q["drug"])))))
    ages = f"BETWEEN {int(q['from_age'])} AND {int(q['to_age'])}"
    for n, (option, limits) in enumerate(q["lab"]):  # every limit must hold for the same test result
        test = ["o.code = ?"] + [f"o.value {COMPARE[word]} ?" for word, _ in limits]
        values += [option["code"]] + [number for _, number in limits]
        if q["after"]:
            test.append("o.date > (SELECT day FROM dosed WHERE dosed.pid = o.pid)")  # a later day, never the same day
        if q["age_at"] == "lab":
            test.append(f"o.age {ages}")
        tables.append((f"lab{n}", f"SELECT pid, min(age) AS age FROM observations o WHERE {' AND '.join(test)} GROUP BY pid"))
    age = latest(q["age_at"], "age")
    where = [f"{age} {ages}"]
    if q["sex"]:
        where.append("p.sex = ?")
        values.append(q["sex"])
    sql = ("WITH " + ", ".join(f"{name} AS ({table})" for name, table in tables)
           + f" SELECT p.sex, {age} FROM patients p" + "".join(f" JOIN {name} USING (pid)" for name, _ in tables)
           + " WHERE " + " AND ".join(where))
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


def join_small(groups):
    """A group under 10 joins its smaller neighbour (the left one on a tie) until none is left."""
    while len(groups) > 1 and min(n for *_, n in groups) < SMALLEST:
        i = min(range(len(groups)), key=lambda k: groups[k][2])
        pairs = [k for k in (i - 1, i) if 0 <= k < len(groups) - 1]
        left = min(pairs, key=lambda k: groups[k][2] + groups[k + 1][2])
        (a, _, n), (_, b, m) = groups[left:left + 2]
        groups[left:left + 2] = [[a, b, n + m]]
    return groups


def sizes(rows):
    """The total, plus each sex if the split by sex may be shown."""
    return {"all": len(rows), **dict(split_by_sex(rows) or [])}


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
    # One patient can have the same test at 17 and at 30. Then the age groups of two age ranges overlap and could be subtracted.
    if not (q["age_at"] == "lab" and q["age_asked"]):
        low, high = q["from_age"], q["to_age"]
        groups = [(max(a, low), min(b, high)) for a, b in AGE_GROUPS if a <= high and b >= low]
        groups = join_small([[a, b, sum(a <= age <= b for _, age in rows)] for a, b in groups])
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
        text += f" on a later day than their first {both(o['name'] for o in q['drug'])}" if q["after"] else ""
    if q["age_asked"]:
        text += f", aged {age_words(q['from_age'], q['to_age'])} "
        if q["age_at"] == "drug":
            text += f"when they first took {both(o['name'] for o in q['drug'])}"
        elif q["age_at"] == "lab":
            text += f"at the {both(o['name'] for o, _ in q['lab'])} test"
        else:
            text += f"when {both(find.plain_name(o['name']) for o in q['diagnosis'])} was first recorded"
    return text


def count_patients(db, **filters):
    """The only way out: a count of 10 or more, or a refusal that is the same for 0 and for 9."""
    answer = _answer(db, understand(db, **filters))
    if db.execute("SELECT count(*) FROM warnings").fetchone()[0]:
        answer["warning"] = CHECK_DATA
    return answer


def _answer(db, q):
    # Everyone minus the women is the men. So one sex is shown only when the whole split could be shown.
    # The reply never says which group is small: "the men are fine" would point to the women, or to those with no sex recorded.
    everyone = _matching(db, {**q, "sex": None})
    if q["sex"] and not split_by_sex(everyone):
        return {"question": describe(q), "refused": ONE_SEX}
    rows = _matching(db, q)
    if len(rows) < SMALLEST:
        return {"question": describe(q), "refused": REFUSED}
    summary = summarise(rows, q)
    # All ages minus "18 or over" is the children. So the people outside the age range must be none at all, or 10 or more.
    shown = sizes(everyone)
    for low, high in {(0, q["to_age"]), (q["from_age"], 90), (0, 90)} - {(q["from_age"], q["to_age"])}:
        wider = sizes(_matching(db, {**q, "sex": None, "from_age": low, "to_age": high}))
        close = [group for group in wider if group in shown and 0 < wider[group] - shown[group] < SMALLEST]
        if "all" in close or q["sex"] and close:
            return {"question": describe(q), "refused": AGE_RANGE}
        if close:
            summary.pop("Sex", None)
    # The same question with only later tests may differ by a few people. Subtracting the two would show them.
    if q["drug"] and q["lab"] and not q["after"]:
        later = sizes(_matching(db, {**q, "sex": None, "after": True}))
        # A difference of 0 is refused too, because the reply must be the same for 0 and 9.
        if any(abs(n - later[group]) < SMALLEST for group, n in shown.items() if group in later):
            return {"question": describe(q), "refused": EARLIER_TESTS}
        summary.pop("Age", None)  # one age group could still differ by a few
    # Rounded to 100 or more, because "3,535 out of 3,539" would show that 4 patients do not match. Too few to round: left out.
    in_the_data = db.execute("SELECT count(*) FROM patients").fetchone()[0]
    return {"question": describe(q), "count": len(rows), "out_of_about": int(float(f"{in_the_data:.2g}")) if in_the_data >= 1000 else None,
            "summary": summary}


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
    p.add_argument("--lab-after-drug", action="store_true",
                   help="only tests on a later day than the first dose (with several drugs, the last one started)")
    p.add_argument("--min-age", type=int)
    p.add_argument("--max-age", type=int)
    p.add_argument("--sex", choices=["F", "M"])
    args = vars(p.parse_args())
    filters = ("diagnosis", "drug", "lab", "lab_after_drug", "sex", "min_age", "max_age")
    if args["question"] and any(args[f] != p.get_default(f) for f in filters):
        p.error("--question is one fixed question. Leave it out to choose your own filters")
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
    if "warning" in answer:
        print(f"CHECK THIS: {answer['warning']}")
    print(f"Question: {answer['question']}")
    for title, groups in answer.get("summary", {}).items():
        print(f"{title}: " + ", ".join(f"{name} {n:,}" for name, n in groups))


if __name__ == "__main__":
    main()
