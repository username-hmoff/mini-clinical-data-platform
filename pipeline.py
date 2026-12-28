"""Turn four raw patient files into one clean, private dataset.

    python pipeline.py --data <folder with the four CSV files>

Steps: load -> check -> clean -> hide identities and shift dates -> write.
Raw data only lives in memory (or a temporary folder if memory runs out). The output file is built from clean rows alone.
"""
import argparse
import csv
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path

import duckdb

import find
import query

HERE = Path(__file__).resolve().parent
RULES = HERE / "rules"

# Columns we need from each file. Everything else (costs, race, birthplace...) is left behind.
FILES = {
    "patients": ["Id", "BIRTHDATE", "DEATHDATE", "GENDER"],
    "conditions": ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"],
    "medications": ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"],
    "observations": ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"],
}
EVENTS = {"conditions": "START", "medications": "START", "observations": "DATE"}
LONGEST_TEXT = 200  # longer text values are pictures or free notes, which can hide identities
ENOUGH_PEOPLE = 10  # a text answer held by fewer patients than this is removed


class DataError(Exception):
    """The folder cannot be used at all. The message is safe to show."""


# ---------------------------------------------------------------- load

# One value in a line: either "quoted, with commas" or plain text with no quotes or commas.
VALUE = r'"(?:[^"]|"")*"|[^",]*'


def load(db, folder):
    """Read each file as plain text, one record per line, so no line can disappear unnoticed.

    DuckDB's own CSV reader is not used: in our tests one unclosed quote made it silently skip half a file.
    """
    for name, needed in FILES.items():
        path = Path(folder) / f"{name}.csv"
        if not path.is_file():
            raise DataError(f"{name}.csv was not found in {folder}")
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                header = next(csv.reader(f), [])
            db.execute("""CREATE TABLE lines AS SELECT unnest(parts) AS text, generate_subscripts(parts, 1) AS line
                          FROM (SELECT string_split(content, chr(10)) AS parts FROM read_text(?))""", [str(path)])
        except (UnicodeDecodeError, duckdb.InvalidInputException):
            raise DataError(f"{name}.csv is not a UTF-8 text file") from None
        missing = [c for c in needed if c not in header]
        if missing:
            raise DataError(f"{name}.csv has no column named {', '.join(missing)}")

        db.execute("DELETE FROM lines WHERE line = 1 OR (text = '' AND line = (SELECT max(line) FROM lines))")
        db.execute(f"""CREATE TABLE split AS
            SELECT line, CASE
                WHEN NOT contains(text, '"') THEN string_split(text, ',')
                WHEN regexp_full_match(text, '(?:{VALUE})(?:,(?:{VALUE}))*') THEN
                    list_transform(regexp_extract_all(',' || text, ',({VALUE})', 1), lambda v:
                        CASE WHEN v[1] = '"' THEN replace(v[2:-2], '""', '"') ELSE v END)
                END AS v
            FROM (SELECT line, rtrim(text, chr(13)) AS text FROM lines)""")
        good = f"coalesce(len(v), 0) = {len(header)}"
        columns = ", ".join(f'v[{i}] AS "{c}"' for i, c in enumerate(header, 1))
        db.execute(f"CREATE TABLE raw_{name} AS SELECT line, {columns} FROM split WHERE {good}")
        db.execute(f"INSERT INTO rejects SELECT '{name}', line, 'Broken line: wrong number of columns or a stray quote' "
                   f"FROM split WHERE NOT ({good})")
        db.execute("INSERT INTO lines_read SELECT ?, count(*) FROM lines", [name])
        db.execute("DROP TABLE lines; DROP TABLE split")


# ---------------------------------------------------------------- shared SQL helpers

def make_helpers(db, key):
    """Small SQL functions used by every table."""
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise DataError("The secret key file is damaged. Restore it, or delete it to make new IDs.")
    db.execute("CREATE MACRO filled(x) AS nullif(trim(x), '')")
    # Use the calendar date exactly as written. Reading it as a moment in time could move it a day.
    db.execute("""CREATE MACRO as_day(x) AS CASE WHEN regexp_matches(trim(x), '^\\d{4}-\\d{2}-\\d{2}([T ].*)?$')
                  THEN try_cast(left(trim(x), 10) AS DATE) END""")
    # Whole birthdays passed.
    db.execute("""CREATE MACRO age_on(born, d) AS year(d) - year(born)
                  - (month(d) * 100 + day(d) < month(born) * 100 + day(born))::INT""")
    # Keyed double hash: the same person always gets the same ID, and without the key it cannot be redone.
    db.execute(f"CREATE MACRO keyed(kind, x) AS sha256('{key}' || sha256('{key}' || kind || ':' || x))")
    db.execute("CREATE MACRO made_up_id(prefix, x) AS prefix || upper(left(keyed(prefix, x), 12))")
    # One shift per patient, 1 to 365 days earlier or later, never 0.
    db.execute("""CREATE MACRO shift_days(x) AS
                  (('0x' || left(keyed('shift', x), 8))::UINTEGER % 730)::INT
                  - CASE WHEN ('0x' || left(keyed('shift', x), 8))::UINTEGER % 730 < 365 THEN 365 ELSE 364 END""")


def quote(text):
    return "'" + text.replace("'", "''") + "'"


def count(db, table, where="true"):
    return db.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0]


def split_rejects(db, name, reason_sql, source):
    """Give every row a reason (or none), log the rejected ones, keep the rest in good_<name>."""
    db.execute(f"CREATE TABLE checked_{name} AS SELECT *, {reason_sql} AS reason FROM {source}")
    db.execute(f"INSERT INTO rejects SELECT '{name}', line, reason FROM checked_{name} WHERE reason IS NOT NULL")
    db.execute(f"CREATE VIEW good_{name} AS SELECT * FROM checked_{name} WHERE reason IS NULL")


def repeat_number(db, name):
    """1 for the first copy of a row, 2 and up for exact repeats."""
    columns = [r[0] for r in db.execute(f"DESCRIBE raw_{name}").fetchall() if r[0] != "line"]
    return "row_number() OVER (PARTITION BY " + ", ".join(f'"{c}"' for c in columns) + " ORDER BY line)"


# ---------------------------------------------------------------- check

def check_patients(db):
    split_rejects(db, "patients", """CASE
            WHEN copy > 1 THEN 'Repeated row: exact copy of an earlier row'
            WHEN id IS NULL THEN 'Patient ID is blank'
            WHEN versions > 1 THEN 'Same patient ID on rows that disagree'
            WHEN born IS NULL THEN 'Birth date is blank or impossible'
            WHEN born > current_date THEN 'Birth date is in the future'
        END""", f"""(
            SELECT *, count(*) FILTER (WHERE copy = 1) OVER (PARTITION BY id) AS versions
            FROM (SELECT line, filled("Id") AS id, as_day("BIRTHDATE") AS born, as_day("DEATHDATE") AS died,
                         CASE upper(filled("GENDER")) WHEN 'F' THEN 'F' WHEN 'M' THEN 'M' ELSE 'unknown' END AS sex,
                         {repeat_number(db, "patients")} AS copy
                  FROM raw_patients))""")
    db.execute("""CREATE TABLE people AS
        SELECT id, born, died, sex, made_up_id('PT-', id) AS pid, shift_days(id) AS shift FROM good_patients""")
    if count(db, "people") != db.execute("SELECT count(DISTINCT pid) FROM people").fetchone()[0]:
        raise DataError("Two patients got the same made-up ID. Delete the secret key and run again.")


def check_events(db, name, extra="", source=None, no_code="""WHEN typed_code IS NULL THEN 'Code is blank'
                WHEN code IS NULL THEN 'Code is not a code: it could be typed text'"""):
    """Rules shared by conditions, medications and observations. The first rule that fails is the reason."""
    when = EVENTS[name]
    # A name could be typed into the code too. Keep what looks like a code (44054006, 4548-4, E11.9) or what enough known patients share (QALY).
    safe_code = f"""CASE WHEN regexp_full_match(filled("CODE"), '[A-Za-z]?[0-9][0-9A-Za-z.]{{0,17}}(-[0-9]{{1,2}})?') OR filled("CODE") IN (
        SELECT filled("CODE") FROM raw_{name} JOIN people ON id = filled("PATIENT") GROUP BY ALL HAVING count(DISTINCT pid) >= {ENOUGH_PEOPLE})
        THEN filled("CODE") END"""
    split_rejects(db, name, f"""CASE
            WHEN copy > 1 THEN 'Repeated row: exact copy of an earlier row'
            WHEN patient IS NULL THEN 'Patient ID is blank'
            WHEN pid IS NULL AND patient IN (SELECT id FROM checked_patients WHERE id IS NOT NULL)
                THEN 'Belongs to a patient whose own record was rejected'
            WHEN pid IS NULL THEN 'Unknown patient: no readable row in patients.csv'
            {no_code}
            WHEN date_written IS NULL THEN 'Date is blank'
            WHEN d IS NULL THEN 'Impossible or unreadable date'
            WHEN d < born THEN 'Date is before the patient was born'
            WHEN d > current_date THEN 'Date is in the future'
            {extra}
        END""", f"""(
            SELECT r.*, p.*, filled(r."{when}") AS date_written, as_day(r."{when}") AS d
            FROM (SELECT * EXCLUDE ("PATIENT", "CODE"), filled("PATIENT") AS patient, filled("CODE") AS typed_code, {safe_code} AS code,
                         {repeat_number(db, name)} AS copy FROM {source or "raw_" + name}) r
            LEFT JOIN people p ON p.id = r.patient)""")


# ---------------------------------------------------------------- clean

def load_rules(db):
    def table(file, name, types):
        db.execute(f"""CREATE TABLE {name} AS SELECT * FROM
                       read_csv({quote(str(RULES / file))}, header=true, auto_detect=false, columns={types})""")
    table("units.csv", "unit_rules", "{'code':'VARCHAR','from_unit':'VARCHAR','low':'DOUBLE','high':'DOUBLE',"
          "'factor':'DOUBLE','offset':'DOUBLE','decimals':'INT','to_unit':'VARCHAR','why':'VARCHAR'}")
    table("labs.csv", "labs", "{'code':'VARCHAR','name':'VARCHAR','unit':'VARCHAR','min':'DOUBLE','max':'DOUBLE',"
          "'flag_below':'DOUBLE','flag_above':'DOUBLE'}")


def clean_drug_names(db):
    """Match each drug description to its generic ingredients using rules/drugs.csv."""
    with open(RULES / "drugs.csv", encoding="utf-8", newline="") as f:
        rules = [(re.compile(rf"\b{re.escape(r['word'])}\b"), r["generic"]) for r in csv.DictReader(f)]
    db.execute("CREATE TABLE drug_names (written VARCHAR, drug VARCHAR, known BOOLEAN)")
    real_drugs = {generic for _, generic in rules}
    names, people = [], {}  # people: who takes each drug that is not in the rules
    for written, patients in db.execute('SELECT "DESCRIPTION", list(DISTINCT pid) FROM good_medications '
                                        'WHERE filled("DESCRIPTION") IS NOT NULL GROUP BY ALL').fetchall():
        text = " ".join(written.lower().split())
        found, known, parts = set(), True, text.split(" / ")  # "a 5 MG / b 20 MG" is one pill with two drugs
        for part in parts:
            generics = {generic for pattern, generic in rules if pattern.search(part)}
            if not generics:  # keep the unknown ingredient's own name, without its strength
                known = False
                generics = {re.sub(r"\s[\d.].*", "", part) if len(parts) > 1 else text}
                people.setdefault(*generics, set()).update(patients)
            found |= generics
        names.append((written, found, known))
    for written, found, known in names:  # free text again: an unknown name needs enough patients behind it
        found = {name if name in real_drugs or len(people[name]) >= ENOUGH_PEOPLE else "not named" for name in found}
        db.execute("INSERT INTO drug_names VALUES (?, ?, ?)", [written, " + ".join(sorted(found)), known])


def clean_labs(db):
    """Give each lab result one unit and check that the value is possible."""
    # 1. Fix spelling of units, then apply the rule for that test. A rule only fires inside its value range.
    db.execute("""CREATE TABLE lab_values AS
        WITH spelled AS (
            SELECT o.line, filled(o."CODE") AS code, filled(o."VALUE") AS written, filled(o."UNITS") AS written_unit,
                   CASE WHEN s.code IS NULL THEN filled(o."UNITS") ELSE s.to_unit END AS unit, s.why AS spelling,
                   (lower(trim(o."TYPE")) = 'numeric' OR l.code IS NOT NULL) AS numeric,
                   try_cast(filled(o."VALUE") AS DOUBLE) AS number
            FROM raw_observations o
            LEFT JOIN unit_rules s ON s.code = '*' AND s.from_unit = filled(o."UNITS")
            LEFT JOIN labs l ON l.code = filled(o."CODE")),
        converted AS (
            SELECT s.*, r.why AS conversion, r.to_unit,
                   round(s.number * r.factor + r."offset", coalesce(r.decimals, 6)) AS new_number
            FROM spelled s LEFT JOIN unit_rules r ON r.code = s.code AND r.from_unit = s.unit AND s.numeric
                 AND s.number BETWEEN coalesce(r.low, '-inf') AND coalesce(r.high, 'inf'))
        SELECT line, code, written, written_unit, numeric,
               coalesce(new_number, number) AS number, coalesce(to_unit, unit) AS unit,
               coalesce(conversion, spelling) AS rule
        FROM converted""")
    # 2. The one unit each test must end up in: from rules/labs.csv, else the most common one in this folder.
    db.execute("""CREATE TABLE one_unit AS
        SELECT code, unit FROM labs UNION ALL
        SELECT code, arg_max(unit, n) FROM (SELECT code, unit, count(*) AS n FROM lab_values
            WHERE numeric AND unit IS NOT NULL AND code NOT IN (SELECT code FROM labs) GROUP BY ALL) GROUP BY code""")
    db.execute("""CREATE VIEW in_labs AS SELECT o.*, v.* EXCLUDE (line, code, written), u.unit AS right_unit,
            l.min AS lowest, l.max AS highest, l.flag_below, l.flag_above
        FROM raw_observations o JOIN lab_values v USING (line)
        LEFT JOIN one_unit u ON u.code = v.code LEFT JOIN labs l ON l.code = v.code""")


LAB_RULES = """
            WHEN filled("VALUE") IS NULL THEN 'Value is blank'
            WHEN numeric AND (number IS NULL OR NOT isfinite(number)) THEN 'Value should be a number but is not'
            WHEN numeric AND unit IS DISTINCT FROM right_unit THEN 'Unit is not known for this test'
            WHEN number < lowest OR number > highest THEN 'Impossible value for this test and unit'"""


# ---------------------------------------------------------------- write

def write_clean(db, out_file):
    """Build a brand-new file from clean rows only, so no raw value can linger inside it."""
    db.execute(f"ATTACH {quote(str(out_file))} AS clean")
    db.execute("""CREATE TABLE clean.patients AS SELECT pid, sex FROM people ORDER BY pid""")

    # One name per code: the longest wording, then alphabetical, so every run picks the same one.
    # Someone may have typed a patient's name into a description, so a wording needs enough patients behind it.
    names = f"""(SELECT code, coalesce(arg_max(text, (length(text), text)) FILTER (people >= {ENOUGH_PEOPLE}), 'not named') AS name
               FROM (SELECT code, "DESCRIPTION" AS text, count(DISTINCT pid) AS people FROM good_{{0}} GROUP BY ALL) GROUP BY code)"""
    db.execute(f"""CREATE TABLE common_units AS
        SELECT unit FROM good_observations GROUP BY unit HAVING count(DISTINCT pid) >= {ENOUGH_PEOPLE}""")
    # Age is worked out from the real dates before shifting, because shifting can move a birthday.
    shared = "pid, made_up_id('VS-', filled(\"ENCOUNTER\")) AS visit"
    stop = """CASE WHEN as_day("STOP") >= d THEN as_day("STOP") + shift END AS stop_date"""

    db.execute(f"""CREATE TABLE clean.conditions AS
        SELECT {shared}, d + shift AS start_date, {stop}, code, n.name, least(age_on(born, d), 90) AS age_at_start
        FROM good_conditions JOIN {names.format("conditions")} n USING (code) ORDER BY code, pid, start_date""")
    db.execute(f"""CREATE TABLE clean.medications AS
        SELECT {shared}, d + shift AS start_date, {stop}, code, coalesce(g.drug, 'not named') AS drug,
               least(age_on(born, d), 90) AS age_at_start
        FROM good_medications LEFT JOIN drug_names g ON g.written = "DESCRIPTION" ORDER BY drug, pid, start_date""")
    # Free text can hold a name or a real date, so keep only answers that many patients share ("Never smoker").
    db.execute(f"""CREATE TABLE common_text AS
        SELECT code, filled("VALUE") AS text, true AS common FROM good_observations
        WHERE NOT numeric AND length(filled("VALUE")) <= {LONGEST_TEXT}
        GROUP BY ALL HAVING count(DISTINCT pid) >= {ENOUGH_PEOPLE}""")
    db.execute(f"""CREATE TABLE clean.observations AS
        SELECT {shared}, d + shift AS date, code, coalesce(l.name, n.name) AS name,
               CASE WHEN numeric THEN number END AS value,
               CASE WHEN o.unit IN (SELECT unit FROM labs UNION ALL SELECT to_unit FROM unit_rules UNION ALL SELECT unit FROM common_units) THEN o.unit END AS unit,
               CASE WHEN common THEN written_value END AS text_value,
               CASE WHEN numeric AND rule IS NOT NULL THEN written_value END AS original_value,
               CASE WHEN numeric AND rule IS NOT NULL THEN written_unit END AS original_unit, rule,
               coalesce(number < o.flag_below OR number > o.flag_above, false) AS unusual,
               least(age_on(born, d), 90) AS age
        FROM (SELECT * REPLACE (CASE WHEN numeric THEN number END AS number), filled("VALUE") AS written_value
              FROM good_observations) o
        JOIN {names.format("observations")} n USING (code) LEFT JOIN labs l USING (code)
        LEFT JOIN common_text c ON NOT numeric AND c.code = o.code AND c.text = written_value
        ORDER BY code, pid, date""")


def count_rules(db):
    """How many rows each rule touched. Rules that touched nothing are shown too."""
    rows = []
    add = lambda file, rule, n: rows.append((file, rule, n))
    for file, reason, n in db.execute("SELECT file, reason, count(*) FROM rejects GROUP BY ALL ORDER BY ALL").fetchall():
        add(file, "REMOVED: " + reason, n)
    for file in ("conditions", "medications"):
        add(file, "FIXED: stop date before the start date, or unreadable, was blanked",
            count(db, f"good_{file}", 'filled("STOP") IS NOT NULL AND (as_day("STOP") IS NULL OR as_day("STOP") < d)'))
        add(file, "KEPT, REPORTED: stop date is blank, which means still ongoing", count(db, f"good_{file}", 'filled("STOP") IS NULL'))
    add("patients", "KEPT, REPORTED: death date is blank, which means alive", count(db, "good_patients", "died IS NULL"))
    add("medications", "KEPT, REPORTED: code is blank, but the drug name is there", count(db, "good_medications", "code IS NULL"))
    add("observations", "KEPT, REPORTED: unit is blank", count(db, "good_observations", "unit IS NULL"))
    add("observations", f"FIXED: unknown unit shared by fewer than {ENOUGH_PEOPLE} patients was blanked",
        count(db, "clean.observations", "unit IS NULL") - count(db, "good_observations", "unit IS NULL"))
    for file in ("conditions", "observations"):
        add(file, f"FIXED: name shared by fewer than {ENOUGH_PEOPLE} patients replaced by 'not named'", count(db, f"clean.{file}", "name = 'not named'"))
    for file in EVENTS:
        add(file, "KEPT, REPORTED: visit ID is blank", count(db, f"good_{file}", 'filled("ENCOUNTER") IS NULL'))
        add(file, "KEPT, REPORTED: dated after the patient died", count(db, f"good_{file}", "d > died"))
    add("medications", "FIXED: drug description replaced by its generic name",
        count(db, "good_medications JOIN drug_names ON written = \"DESCRIPTION\"", "known"))
    add("medications", "KEPT, REPORTED: a drug not in rules/drugs.csv, so its own description is used, or 'not named' if rare",
        count(db, "good_medications JOIN drug_names ON written = \"DESCRIPTION\"", "NOT known"))
    add("medications", "KEPT, REPORTED: same patient, start time and drug, but another visit, cost or stop time",
        db.execute('SELECT coalesce(sum(n - 1), 0) FROM (SELECT count(*) AS n FROM good_medications '
                   'GROUP BY patient, "START", code)').fetchone()[0])
    for code, why, n in db.execute("""SELECT r.code, r.why, count(o.rule) FROM unit_rules r LEFT JOIN good_observations o
            ON o.rule = r.why AND (r.code = '*' AND r.from_unit = o.written_unit OR r.code = o.code)
            GROUP BY r.code, r.from_unit, r.why ORDER BY 3 DESC, 1, 2""").fetchall():
        add("observations", f"FIXED: {why}" + ("" if code == "*" else f" [{code}]"), n)
    add("observations", "FIXED: picture or long text removed from the row",
        count(db, "good_observations", f'NOT numeric AND length(filled("VALUE")) > {LONGEST_TEXT}'))
    add("observations", f"FIXED: text answer shared by fewer than {ENOUGH_PEOPLE} patients removed from the row",
        count(db, "good_observations o", f'''NOT numeric AND length(filled("VALUE")) <= {LONGEST_TEXT} AND NOT EXISTS
              (FROM common_text c WHERE c.code = o.code AND c.text = filled(o."VALUE"))'''))
    add("observations", "KEPT, REPORTED: value is possible but medically unusual", count(db, "clean.observations", "unusual"))
    for file in EVENTS:
        add(file, "FIXED: time of day dropped so every date has one format",
            count(db, f"good_{file}", "length(date_written) > 10"))
    return rows


def check_totals(db):
    """Every line in must be a line out: kept + removed = read. Stops the run if a row went missing."""
    totals = []
    for name in FILES:
        lines = db.execute("SELECT n FROM lines_read WHERE file = ?", [name]).fetchone()[0]
        kept, removed = count(db, f"clean.{name}"), count(db, "rejects", f"file = '{name}'")
        if lines != kept + removed:
            raise DataError(f"{name}: read {lines} rows but kept {kept} and removed {removed}")
        totals.append((name, lines, kept, removed))
    return totals


def write_reports(db, out, totals, rules):
    db.execute("CREATE TABLE clean.rules_report (file VARCHAR, rule VARCHAR, rows_affected BIGINT)")
    db.executemany("INSERT INTO clean.rules_report VALUES (?, ?, ?)", rules)
    with open(out / "rejected_rows.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["file", "line", "reason"])  # never the row itself: that would leak it
        writer.writerows(db.execute("SELECT * FROM rejects ORDER BY file, line").fetchall())
    text = ["# Cleaning report", "", "Every row read is either kept or listed in `rejected_rows.csv`.", "",
            "| File | Rows read | Kept | Removed |", "|---|---:|---:|---:|"]
    text += [f"| {n} | {a:,} | {b:,} | {c:,} |" for n, a, b, c in totals]
    text += ["", "| File | Rule | Rows affected |", "|---|---|---:|"]
    text += [f"| {f} | {r} | {n:,} |" for f, r, n in rules]
    db.execute("USE clean")  # query.codes lists only what 10 or more patients have
    missing = [f"- {kind}: {option['name']}" for kind in ("diagnosis", "drug", "lab") for option in query.codes(db, kind)
               if not find.other_words(kind, option["name"])]
    db.execute("USE memory")
    text += ["", "Names with no everyday words yet. Add some to `rules/phrases.csv` so they are easier to find:", ""]
    text += missing or ["- none"]
    (out / "report.md").write_text("\n".join(text) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- run

def read_key(path):
    """The key links real people to made-up IDs, so it stays on this computer and out of the repo."""
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as f:  # Mac and Linux: only this user. Windows: the folder decides
            f.write(secrets.token_hex(32))
    return path.read_text(encoding="ascii").strip()


def run(data, out=HERE / "out", key_file=HERE / "private" / "secret.key"):
    """Run every step. Returns the path of the clean database."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    final = out / "clinic.duckdb"
    # Raw data may spill into scratch if memory runs out. Both folders are deleted at the end.
    with tempfile.TemporaryDirectory() as scratch, tempfile.TemporaryDirectory(dir=out, prefix="building-") as building:
        building = Path(building)
        db = duckdb.connect(config={"temp_directory": scratch})
        try:
            db.execute("CREATE TABLE rejects (file VARCHAR, line BIGINT, reason VARCHAR)")
            db.execute("CREATE TABLE lines_read (file VARCHAR, n BIGINT)")
            make_helpers(db, read_key(key_file))
            load(db, data)
            check_patients(db)
            load_rules(db)
            clean_labs(db)
            check_events(db, "conditions")
            # A drug is found by its name, so a blank code alone is no reason to lose a first metformin date.
            check_events(db, "medications", no_code="""WHEN code IS NULL AND filled("DESCRIPTION") IS NULL
                THEN 'Code and drug name are both blank'""")
            clean_drug_names(db)
            check_events(db, "observations", LAB_RULES, source="in_labs")
            write_clean(db, building / final.name)
            totals = check_totals(db)
            write_reports(db, building, totals, count_rules(db))
            db.execute("DETACH clean")
        finally:
            db.close()
        # A failed run never replaces good files. The database goes first because an open one cannot be replaced.
        try:
            for name in (final.name, "report.md", "rejected_rows.csv"):
                os.replace(building / name, out / name)
        except PermissionError:
            raise DataError(f"{name} in {out} is open in another program. Close it (for example app.py) and run again") from None
    return final


def main():
    parser = argparse.ArgumentParser(description="Build the clean, private dataset.")
    parser.add_argument("--data", required=True, help="folder holding the four CSV files")
    parser.add_argument("--out", default=HERE / "out", help="where to write the results")
    parser.add_argument("--key-file", default=HERE / "private" / "secret.key", help="secret key for made-up IDs")
    args = parser.parse_args()
    started = time.time()
    try:
        path = run(args.data, args.out, args.key_file)
    except DataError as problem:
        sys.exit(f"Stopped: {problem}")
    print((Path(args.out) / "report.md").read_text(encoding="utf-8"))
    print(f"Done in {time.time() - started:.0f} seconds. Clean data: {path}")


if __name__ == "__main__":
    main()
