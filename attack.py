"""Attack our own output and print an honest scorecard.

    python attack.py --data <folder>

Plays an outsider holding the output files, then an outsider who can only ask questions.
For the data owner only: it needs the raw files to know what a leak would look like.
"""
import argparse
import csv
import re
from pathlib import Path

import duckdb

import pipeline
import query

IDENTIFIERS = ["Id", "SSN", "DRIVERS", "PASSPORT", "FIRST", "LAST", "MAIDEN", "ADDRESS", "LAT", "LON"]


def real_identifiers(folder):
    with open(Path(folder) / "patients.csv", encoding="utf-8-sig", newline="") as f:
        people = list(csv.DictReader(f))
    secrets = {row[c].strip().lower() for row in people for c in IDENTIFIERS if row.get(c, "").strip()}
    for name in pipeline.EVENTS:
        with duckdb.connect() as db:
            path = pipeline.quote(str(Path(folder) / f"{name}.csv"))
            secrets |= {r[0].lower() for r in db.execute(
                f"SELECT DISTINCT \"ENCOUNTER\" FROM read_csv({path}, header=true, all_varchar=true) "
                "WHERE \"ENCOUNTER\" IS NOT NULL").fetchall()}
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


def subtraction(db):
    """Two allowed questions that differ slightly. Their difference can be a handful of people."""
    wide = {**query.RESEARCH_QUESTION, "lab": ["4548-4 at least 5.7"]}
    a, b = ask(db, **query.RESEARCH_QUESTION), ask(db, **wide)
    if "count" not in a or "count" not in b:
        return False
    return 0 < b["count"] - a["count"] < query.SMALLEST


def main():
    parser = argparse.ArgumentParser(description="Attack our own output.")
    parser.add_argument("--data", required=True, help="the raw folder, used only to recognise a leak")
    parser.add_argument("--out", default=query.DATABASE.parent)
    args = parser.parse_args()
    out = Path(args.out)
    db = query.open_clean(out / "clinic.duckdb")
    people, secrets = real_identifiers(args.data)

    leaks, checked = search_for_leaks(db, out, secrets)
    before = unique_people((p["CITY"], p["GENDER"], p["RACE"], p["BIRTHDATE"]) for p in people)
    after = unique_people(db.execute("SELECT sex FROM patients").fetchall())
    singled_out = db.execute("""SELECT count(DISTINCT pid) FROM (SELECT any_value(pid) AS pid
        FROM conditions JOIN patients USING (pid) GROUP BY sex, code, age_at_start HAVING count(DISTINCT pid) = 1)""").fetchone()[0]
    same, total = fingerprints(db)
    small = db.execute(f"SELECT code FROM conditions GROUP BY code HAVING count(DISTINCT pid) < {query.SMALLEST}").fetchall()
    answered = sum("count" in ask(db, diagnosis=[code]) for (code,) in small)
    subtracted = subtraction(db)

    print("ATTACK 1  Search the output for real names, addresses and ID numbers")
    print(f"  {'BLOCKED' if not leaks else 'GOT THROUGH'}: {leaks} found. Looked for {len(secrets):,} identifiers "
          f"in {checked:,} different values.\n")
    print("ATTACK 2  Look people up by city, sex, race and birth date, without their names")
    print(f"  {'BLOCKED' if not after else 'GOT THROUGH'}: {before:,} of {len(people):,} people were unique in the raw file. "
          f"{after:,} are unique now, because only sex is left of the four.\n")
    print("ATTACK 3  Ask about every rare diagnosis")
    print(f"  {'BLOCKED' if not answered else 'GOT THROUGH'}: {len(small)} questions asked, {answered} answered.\n")
    print("ATTACK 4  Ask two allowed questions and subtract the answers")
    print("  GOT THROUGH: the difference is a group of under 10. Known limit, explained in WRITEUP.md.\n" if subtracted
          else "  No small group found with this pair of questions, but the weakness remains.\n")
    print("ATTACK 5  Steal the clean file, knowing someone's sex, one diagnosis and their age at the time")
    print(f"  {'GOT THROUGH' if singled_out else 'BLOCKED'}: {singled_out:,} of {len(people):,} people can be singled out.\n")
    print("ATTACK 6  Steal the clean file and match the gaps between diagnoses")
    print(f"  {'GOT THROUGH' if same else 'BLOCKED'}: {same:,} of {total:,} people have a unique pattern. Shifting hides dates, "
          "not gaps.\n  So researchers get the query tool, never the file.")


if __name__ == "__main__":
    main()
