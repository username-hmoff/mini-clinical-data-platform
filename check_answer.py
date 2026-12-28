"""Answer the research question a second way: straight from the raw files, with no database and no pipeline code.

    python check_answer.py --data <folder>

If this and query.py ever disagree, one of them is wrong. For the data owner only: it reads raw records.
"""
import argparse
import csv
from datetime import date
from pathlib import Path


def rows(folder, name):
    with open(Path(folder) / f"{name}.csv", encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def day(text):
    """The date as written, or None if it is blank or impossible."""
    try:
        return date.fromisoformat((text or "").strip()[:10])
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
    if unit == "mmol/mol":
        value, unit = round(0.09148 * value + 2.152, 1), "%"
    return value if unit == "%" and 2 <= value <= 25 else None


def answer(folder):
    csv.field_size_limit(2**31 - 1)  # some values are whole pictures
    born = {r["Id"]: day(r["BIRTHDATE"]) for r in rows(folder, "patients")}

    def usable(row, when):
        """The date of this row, or None if the patient is unknown or the date cannot be right."""
        birth, d = born.get(row["PATIENT"]), day(row[when])
        return d if birth and d and birth <= d <= date.today() else None

    diabetes = {r["PATIENT"] for r in rows(folder, "conditions") if r["CODE"] == "44054006" and usable(r, "START")}
    first = {}
    for r in rows(folder, "medications"):
        if "metformin" in (r["DESCRIPTION"] or "").lower() and usable(r, "START"):
            first[r["PATIENT"]] = min(usable(r, "START"), first.get(r["PATIENT"], date.max))
    adults = {p for p, started in first.items() if p in diabetes and age(born[p], started) >= 18}
    return len({r["PATIENT"] for r in rows(folder, "observations")
                if r["CODE"] == "4548-4" and r["PATIENT"] in adults and usable(r, "DATE")
                and usable(r, "DATE") > first[r["PATIENT"]] and (hba1c(r) or 0) > 5.7})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    number = answer(parser.parse_args().data)
    print(f"Independent count: {number}" if number >= 10 else "Independent count: fewer than 10")
