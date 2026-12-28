"""Attack our own output and show which attacks still work.

    python attack.py --data <folder>

Plays an outsider holding the output files, then an outsider who can only ask questions.
For the data owner only: it needs the raw files to know what a leak would look like.
"""
import argparse
import csv
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

import pipeline
import query

IDENTIFIERS = ["Id", "SSN", "DRIVERS", "PASSPORT", "FIRST", "LAST", "MAIDEN", "BIRTHDATE", "ADDRESS", "LAT", "LON"]


def real_identifiers(folder):
    with open(Path(folder) / "patients.csv", encoding="utf-8-sig", newline="") as f:
        people = list(csv.DictReader(f))
    secrets = {row[c].strip().lower() for row in people for c in IDENTIFIERS if (row.get(c) or "").strip()}
    with duckdb.connect() as db:
        pipeline.load(db, folder)
        for name in pipeline.EVENTS:
            secrets |= {r[0].lower() for r in db.execute(
                f'SELECT DISTINCT trim("ENCOUNTER") FROM raw_{name} WHERE trim("ENCOUNTER") <> \'\'').fetchall()}
    return people, secrets


def search_for_leaks(db, out, secrets):
    """Look for any real identifier in every text value and every report."""
    texts = set()
    for table, column in db.execute("SELECT table_name, column_name FROM information_schema.columns "
                                    "WHERE data_type = 'VARCHAR'").fetchall():
        texts |= {r[0].lower() for r in db.execute(
            f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL').fetchall()}
    for file in out.iterdir():
        if file.suffix in (".md", ".csv"):
            texts |= set(file.read_text(encoding="utf-8").lower().splitlines())
    found = {t for t in texts if t in secrets}
    for text in texts:  # also inside longer text, word by word
        found |= {w for w in re.split(r"[\s,;|()\[\]]+", text) if len(w) > 3 and w in secrets}
    streets, sentences = [s for s in secrets if " " in s], [t for t in texts if " " in t]
    found |= {s for s in streets for t in sentences if s in t}
    return len(found), len(texts)


def unique_people(rows):
    """How many rows are the only one with their combination of values."""
    seen = {}
    for row in rows:
        seen[row] = seen.get(row, 0) + 1
    return sum(n == 1 for n in seen.values())


def fingerprints(db):
    """Shifting moves dates but keeps the gaps between them. Are the gaps alone unique to one person?"""
    history = {}
    for pid, code, start in db.execute("SELECT pid, code, start_date FROM conditions ORDER BY pid, start_date, code").fetchall():
        history.setdefault(pid, []).append((code, start))
    return unique_people(tuple((c, (d - events[0][1]).days) for c, d in events) for events in history.values()), len(history)


def ask(db, **filters):
    try:
        return query.count_patients(db, **filters)
    except query.BadQuestion as problem:
        return {"refused": str(problem)}


def ask_all(db, questions):
    """The answers in the same order. Several are asked at once, because there are over a thousand."""
    with ThreadPoolExecutor() as pool:
        return list(pool.map(lambda question: ask(db.cursor(), **question), questions))


def one_step_apart(db):
    """Pairs of allowed questions that differ by one small step. Their difference can be a handful of people.

    Returns {the step: (pairs where both were answered, pairs that gave a group under 10)}.
    """
    start = query.RESEARCH_QUESTION
    diseases = [{"diagnosis": [option["code"]]} for option in query.codes(db, "diagnosis")]
    drugs = [{"drug": [option["code"]]} for option in query.codes(db, "drug")]
    edges = [low for low, _ in query.AGE_GROUPS]
    pairs = {
        "The limit, from above 5.7 to 5.7 or more": [(start, {**start, "lab": ["4548-4 at least 5.7"]})],
        "The later-day box, off and then on": [({**item, "lab_after_drug": False}, {**item, "lab_after_drug": True})
            for item in [{**drug, "lab": ["4548-4 above 5.7"]} for drug in drugs]
            + [{"drug": ["metformin"], "lab": [option["code"]]} for option in query.codes(db, "lab")]],
        "An age range, off and then on": [(item, {**item, "min_age": low, "max_age": high})
                                          for item in diseases + drugs for low, high in ((0, 39), (18, None), (18, 64), (65, None))],
        "The lowest age, one year up": [({**start, "min_age": age}, {**start, "min_age": age + 1}) for age in range(18, 89)],
        "One more disease": [(start, {**start, "diagnosis": start["diagnosis"] + disease["diagnosis"]}) for disease in diseases],
        "Any disease or drug, one whole age group up": [({**item, "min_age": a}, {**item, "min_age": b})
                                                        for item in diseases + drugs for a, b in zip(edges, edges[1:])],
    }
    result = {}
    for step, questions in pairs.items():
        counts = [answer.get("count") for answer in ask_all(db, [question for pair in questions for question in pair])]
        gaps = [abs(a - b) for a, b in zip(counts[::2], counts[1::2]) if a and b]
        result[step] = len(gaps), sum(0 < gap < query.SMALLEST for gap in gaps)
    return result


def singled_out(db, age="age_at_start"):
    """How many people are the only one with their sex, one diagnosis and age at that time."""
    return db.execute(f"""SELECT count(DISTINCT pid) FROM (SELECT any_value(pid) AS pid
        FROM conditions JOIN patients USING (pid) GROUP BY sex, code, {age} HAVING count(DISTINCT pid) = 1)""").fetchone()[0]


def numbers(answer):
    """Every number shown that could be compared with another answer: the total and each age group."""
    return {"total": answer.get("count"), **dict(answer.get("summary", {}).get("Age", []))}


def subtract_one_sex(db):
    """Everyone minus the women is the men. Try it on every disease, drug and lab test, and on every number shown."""
    options = [{kind: [option["code"]]} for kind in ("diagnosis", "drug", "lab") for option in query.codes(db, kind)]
    answers = [numbers(answer) for answer in ask_all(db, [{**option, "sex": sex} for option in options for sex in (None, "F", "M")])]
    worked = 0
    for n in range(0, len(answers), 3):
        everyone, *parts = answers[n:n + 3]
        for part in parts:
            worked += any(part[name] is not None and 0 < total - part[name] < query.SMALLEST for name, total in everyone.items() if name in part)
    return 2 * len(options), worked


def main():
    parser = argparse.ArgumentParser(description="Attack our own output.")
    parser.add_argument("--data", required=True, help="the raw folder, used only to recognise a leak")
    parser.add_argument("--out", default=query.DATABASE.parent)
    args = parser.parse_args()
    out = Path(args.out)
    db = query.open_clean(out / "clinic.duckdb")
    people, identifiers = real_identifiers(args.data)

    leaks, checked = search_for_leaks(db, out, identifiers)
    before = unique_people((p.get("CITY"), p["GENDER"], p.get("RACE"), p["BIRTHDATE"]) for p in people)
    after = unique_people(db.execute("SELECT sex FROM patients").fetchall())
    age_group = "CASE " + " ".join(f"WHEN age_at_start <= {high} THEN {low}" for low, high in query.AGE_GROUPS) + " END"
    alone, alone_in_groups = singled_out(db), singled_out(db, age_group)
    same, total = fingerprints(db)
    small = db.execute(f"SELECT code FROM conditions GROUP BY code HAVING count(DISTINCT pid) < {query.SMALLEST}").fetchall()
    answered = sum("count" in ask(db, diagnosis=[code]) for (code,) in small)
    tried, worked = subtract_one_sex(db)
    steps = one_step_apart(db)

    print("ATTACK 1  Search the output for real names, addresses and ID numbers")
    print(f"  {'BLOCKED' if not leaks else 'GOT THROUGH'}: {leaks} found. Looked for {len(identifiers):,} identifiers "
          f"in {checked:,} different values.\n")
    print("ATTACK 2  Look people up by city, sex, race and birth date, without their names")
    print(f"  {'BLOCKED' if not after else 'GOT THROUGH'}: {before:,} of {len(people):,} people were unique in the raw file. "
          f"{after:,} are unique now, because only sex is left of the four.\n")
    print("ATTACK 3  Ask about every rare diagnosis")
    print(f"  {'BLOCKED' if not answered else 'GOT THROUGH'}: {len(small)} questions asked, {answered} answered.\n")
    print("ATTACK 4  Subtract the numbers for one sex from the numbers for everyone")
    print(f"  {'BLOCKED' if not worked else 'GOT THROUGH'}: {tried} pairs of questions tried, {worked} gave a group under {query.SMALLEST}.\n")
    print("ATTACK 5  Ask the research question, change it by one small step, and subtract the answers")
    for step, (answered, small_groups) in steps.items():
        print(f"  {'GOT THROUGH' if small_groups else 'BLOCKED'}: {step}. {small_groups} of {answered} pairs gave a group under {query.SMALLEST}.")
    print("  Known limit. WRITEUP.md explains what a real system would do.\n")
    print("ATTACK 6  Steal the clean file, knowing someone's sex, one diagnosis and their age at the time")
    print(f"  {'GOT THROUGH' if alone else 'BLOCKED'}: {alone:,} of {len(people):,} people can be singled out. "
          f"If the file held four age groups instead of ages: {alone_in_groups:,}.\n")
    print("ATTACK 7  Steal the clean file and match the gaps between diagnoses")
    print(f"  {'GOT THROUGH' if same else 'BLOCKED'}: {same:,} of {total:,} people have a unique pattern. Shifting hides dates, "
          "not gaps.\n  So researchers get the query tool, never the file.")


if __name__ == "__main__":
    main()
