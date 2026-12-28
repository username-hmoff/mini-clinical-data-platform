"""Answer the research question a second way: straight from the raw files, with no database and no pipeline code.

    python check_answer.py --data <folder>

If this and query.py disagree, look at the rows behind the difference: one of them is wrong. For the data owner only: it reads raw records.
"""
import argparse
import csv
from datetime import date
from pathlib import Path

SMALLEST = 10  # typed here again on purpose: this file shares no code with the tool it checks
# The generic name, then every brand that holds it in RxNorm, the official U.S. drug list.
METFORMIN = ("metformin", "glucophage", "actoplus met", "glumetza", "invokamet", "janumet", "jentadueto", "kazano", "kombiglyze",
             "riomet", "segluromet", "synjardy", "trijardy", "xigduo", "zituvimet")

def rows(folder, name):
    with open(Path(folder) / f"{name}.csv", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            row["PATIENT" if "PATIENT" in row else "Id"] = (row.get("PATIENT") or row.get("Id") or "").strip()
            yield row


def day(text):
    """The date as written, or None if it is blank or impossible."""
    try:
        text = (text or "").strip()
        return date.fromisoformat(text[:10]) if text[10:11] in ("", "T", " ") else None
    except ValueError:
        return None


def age(born, on):
    return on.year - born.year - ((on.month, on.day) < (born.month, born.day))


def hba1c(row):
    """The result in %, or None if it cannot be a real one."""
    try:
        value = float(row["VALUE"])
    except (TypeError, ValueError):
        return None
    unit = (row["UNITS"] or "").strip()
    if unit == "mmol/mol" and 10 <= value <= 200:  # the other HbA1c scale
        value, unit = round(0.09148 * value + 2.152, 1), "%"
    return value if unit in ("%", "percent", "%{Hb}") and 2 <= value <= 25 else None


def is_metformin(name):
    return any(word in name.lower() for word in METFORMIN)


def answer(folder):
    csv.field_size_limit(2**31 - 1)  # some values are whole pictures
    people = {}
    for r in rows(folder, "patients"):
        people.setdefault(r["Id"], set()).add((r["BIRTHDATE"], r["DEATHDATE"], r["GENDER"]))
    # Two rows that disagree about one person: we cannot know which is right, so neither counts.
    born = {r["Id"]: day(r["BIRTHDATE"]) for r in rows(folder, "patients") if len(people[r["Id"]]) == 1}

    def usable(row, when):
        """The date of this row, or None if the patient is unknown or the date cannot be right."""
        birth, d = born.get(row["PATIENT"]), day(row[when])
        return d if birth and d and birth <= d <= date.today() else None

    diabetes = {r["PATIENT"] for r in rows(folder, "conditions") if r["CODE"] == "44054006" and usable(r, "START")}
    # A row with a blank name still counts when its code always means metformin.
    names = {}
    for r in rows(folder, "medications"):
        if r["DESCRIPTION"].strip():
            names.setdefault(r["CODE"], set()).add(is_metformin(r["DESCRIPTION"]))
    first = {}
    for r in rows(folder, "medications"):
        metformin = is_metformin(r["DESCRIPTION"]) or not r["DESCRIPTION"].strip() and names.get(r["CODE"]) == {True}
        if metformin and usable(r, "START"):
            first[r["PATIENT"]] = min(usable(r, "START"), first.get(r["PATIENT"], date.max))
    adults = {p for p, started in first.items() if p in diabetes and age(born[p], started) >= 18}
    return len({r["PATIENT"] for r in rows(folder, "observations")
                if r["CODE"] == "4548-4" and r["PATIENT"] in adults and usable(r, "DATE")
                and usable(r, "DATE") > first[r["PATIENT"]] and (hba1c(r) or 0) > 5.7})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    args = parser.parse_args()
    print("Reading the raw files again, with no database and no pipeline code...", flush=True)
    number = answer(args.data)
    print(f"Independent count: {number if number >= SMALLEST else f'fewer than {SMALLEST}'}\nThis should match: python query.py --question")
