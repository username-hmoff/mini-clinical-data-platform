"""Feed the pipeline bad inputs and show how it responds to each.

    python break_it.py --data <folder>

Takes a small sample of the supplied patients, damages copies of their rows, and runs the real pipeline on them.
Everything is made in a temporary folder and deleted afterwards. The supplied files are never changed.
"""
import argparse
import csv
import re
import sys
import tempfile
from pathlib import Path

import duckdb

import pipeline
import query

HERE = Path(__file__).resolve().parent


def sample(folder, seed="demo", with_question=60, others=40):
    """Real rows for a few patients, as {file: [row, ...]}. A different seed picks different patients."""
    db = duckdb.connect()
    pipeline.load(db, folder)
    db.execute("""CREATE TABLE chosen AS
        WITH fits AS (SELECT DISTINCT "PATIENT" AS id FROM raw_medications WHERE "DESCRIPTION" ILIKE '%metformin%'
                      INTERSECT SELECT "PATIENT" FROM raw_conditions WHERE "CODE" = '44054006')
        (SELECT id FROM fits ORDER BY sha256(id || ?) LIMIT ?) UNION ALL
        (SELECT "Id" FROM raw_patients WHERE "Id" NOT IN (FROM fits) ORDER BY sha256("Id" || ?) LIMIT ?)""",
               [seed, with_question, seed, others])
    tables = {}
    for name in pipeline.FILES:
        who = "Id" if name == "patients" else "PATIENT"
        found = db.execute(f'SELECT * EXCLUDE line FROM raw_{name} WHERE "{who}" IN (FROM chosen) ORDER BY line').fetchall()
        with open(Path(folder) / f"{name}.csv", encoding="utf-8-sig", newline="") as f:
            columns = next(csv.reader(f))
        tables[name] = [{c: v and " ".join(v.splitlines()) for c, v in zip(columns, row)} for row in found]
    db.close()
    return tables


def write(tables, folder):
    for name, rows in tables.items():
        with open(Path(folder) / f"{name}.csv", "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)


def bad_rows(tables):
    """(what is wrong, file, damaged row, text we expect in the response)"""
    test = next(r for r in tables["observations"] if r["CODE"] == "4548-4" and re.fullmatch(r"[\d.]+", r["VALUE"] or ""))
    drug, born = tables["medications"][0], tables["patients"][0]
    return [
        ("HbA1c of 48 labelled % (really mmol/mol)", "observations", {**test, "VALUE": "48"}, "Impossible value"),
        ("HbA1c of 48 labelled mmol/mol", "observations", {**test, "VALUE": "48", "UNITS": "mmol/mol"}, "Converted to 6.5 %"),
        ("HbA1c with the unit bananas", "observations", {**test, "UNITS": "bananas"}, "Unit is not known"),
        ("HbA1c value is the word high", "observations", {**test, "VALUE": "high"}, "should be a number"),
        ("HbA1c value is blank", "observations", {**test, "VALUE": ""}, "Value is blank"),
        ("Date of 30 February", "medications", {**drug, "START": "2015-02-30T08:00:00Z"}, "Impossible or unreadable date"),
        ("Date in the year 2999", "medications", {**drug, "START": "2999-01-01T08:00:00Z"}, "in the future"),
        ("Medication in 1850, before the patient was born", "medications",
         {**drug, "PATIENT": born["Id"], "START": "1850-01-01T08:00:00Z"}, "before the patient was born"),
        ("Record for an unknown patient", "conditions",
         {**tables["conditions"][0], "PATIENT": "00000000-0000-0000-0000-000000000000"}, "Unknown patient"),
        ("Exact copy of an earlier row", "conditions", dict(tables["conditions"][0]), "Repeated row"),
    ]


def run_tests(data):
    results = []
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        tables = sample(data)
        if not all(tables.values()) or not any(r["CODE"] == "4548-4" for r in tables["observations"]):
            raise pipeline.DataError("this demo needs at least one row in every file and one HbA1c result (4548-4) to damage")
        cases, lines = bad_rows(tables), []
        for _, file, row, _ in cases:
            tables[file].append(row)
            lines.append(len(tables[file]) + 1)  # +1 for the header line
        write(tables, temp)
        with open(temp / "patients.csv", "a", encoding="utf-8") as f:
            f.write("a,broken,line\n")
        cases.append(("Line with missing columns", "patients", None, "Broken line"))
        lines.append(len(tables["patients"]) + 2)

        clean = pipeline.run(temp, temp / "out", temp / "secret.key")
        with open(temp / "out" / "rejected_rows.csv", encoding="utf-8", newline="") as f:
            reasons = {(r["file"], int(r["line"])): r["reason"] for r in csv.DictReader(f)}
        db = query.open_clean(clean)
        for (what, file, _, expected), line in zip(cases, lines):
            response = reasons.get((file, line))
            if response:
                response = "Removed. " + response
            elif not expected.startswith("Converted"):
                response = "NOT CAUGHT"
            else:
                fixed = db.execute("SELECT value, unit FROM observations "
                                   "WHERE original_value = '48' AND original_unit = 'mmol/mol'").fetchall()
                response = f"Converted to {fixed[0][0]:g} {fixed[0][1]}" if len(fixed) == 1 else "NOT CAUGHT"
            results.append((what, response, expected in response))

        questions = [
            # The values are not printed: they would point to that patient.
            ("Query built to single out one patient: diagnosis=**** min_age=** max_age=**", one_patient(db)),
            ("Database code typed in as a drug name: x' OR '1'='1", {"drug": ["x' OR '1'='1"]}),
        ]
        for what, filters in questions:
            if not filters:
                print(f"SKIPPED: {what}. This folder has no diagnosis common enough to ask about.")
                continue
            try:
                answer = query.count_patients(db, **filters)
            except query.BadQuestion as problem:
                answer = {"refused": str(problem)}
            results.append((what, "Refused. " + answer.get("refused", f"ANSWERED {answer}"), "refused" in answer))
        db.close()
    return results


def one_patient(db):
    """Find filters that match exactly one person, the way an insider might."""
    common = [option["code"] for option in query.codes(db, "diagnosis")]
    found = db.execute("""SELECT code, age_at_start FROM conditions
        WHERE list_contains(?, code) GROUP BY ALL HAVING count(DISTINCT pid) = 1 ORDER BY ALL LIMIT 1""", [common]).fetchone()
    if not found:
        return None
    code, age = found
    return {"diagnosis": [code], "min_age": age, "max_age": age if age < 90 else None}


def main():
    parser = argparse.ArgumentParser(description="Show how the pipeline handles bad inputs.")
    parser.add_argument("--data", required=True)
    try:
        results = run_tests(parser.parse_args().data)
    except pipeline.DataError as problem:
        sys.exit(f"Stopped: {problem}")
    for number, (what, response, passed) in enumerate(results, 1):
        print(f"{number:>2}. {'PASS' if passed else 'FAIL'}  {what}\n          -> {response}")
    failed = sum(not r[2] for r in results)
    print(f"\n{len(results) - failed} of {len(results)} bad inputs handled as expected")
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
