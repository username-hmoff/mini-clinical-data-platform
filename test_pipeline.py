"""Automatic tests. They run on small samples of the supplied patients, in temporary folders.

    python test_pipeline.py --data <folder>
"""
import argparse
import csv
import itertools
import json
import random
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import app
import attack
import break_it
import check_answer
import find
import pipeline
import query

DATA = None
QUESTION = query.RESEARCH_QUESTION


class Folder:
    """Write tables to a temporary folder, run the pipeline there, and open the result."""

    def __init__(self, tables, key="0" * 64):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        break_it.write(tables, self.path)
        self.key(key)

    def key(self, key):
        (self.path / "secret.key").write_text(key)
        return self

    def __enter__(self):
        self.db = query.open_clean(pipeline.run(self.path, self.path / "out", self.path / "secret.key"))
        return self.db

    def __exit__(self, *_):
        self.db.close()
        self.temp.cleanup()


def exact(db, **filters):
    """The real count, even under 10. Only for tests: it steps around the list of things you can ask about."""
    with mock.patch.object(query, "recognise", lambda options, kind, text: {"code": text, "name": text, "unit": None}):
        return len(query._matching(db, query.understand(db, **filters)))


def copy(tables):
    return {name: [dict(r) for r in rows] for name, rows in tables.items()}


def one_answer_patient(tables):
    """A patient who counts towards the answer, plus the day they started metformin."""
    first = {}
    for r in tables["medications"]:
        if "metformin" in r["DESCRIPTION"].lower():
            first[r["PATIENT"]] = min(first.get(r["PATIENT"], "9999"), r["START"][:10])
    for r in tables["observations"]:
        if r["CODE"] == "4548-4" and r["DATE"][:10] > first.get(r["PATIENT"], "9999") and float(r["VALUE"]) > 5.7:
            return r["PATIENT"], date.fromisoformat(first[r["PATIENT"]])


def alone(tables, patient):
    """Only this patient, so the raw count is 1 or 0."""
    return {name: [r for r in copy(tables)[name] if r["Id" if name == "patients" else "PATIENT"] == patient]
            for name in tables}


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.first, cls.second = break_it.sample(DATA, "first"), break_it.sample(DATA, "second")

    def test_matches_independent_count_on_two_folders_and_many_date_shifts(self):
        for tables in (self.first, self.second):
            for key in ("1" * 64, "a" * 64, "7c" * 32):
                folder = Folder(tables, key)
                expected = check_answer.answer(folder.path)
                with folder as db:
                    self.assertGreater(expected, 0)
                    self.assertEqual(exact(db, **QUESTION), expected)

    def test_the_two_folders_hold_different_patients(self):
        ids = [{r["Id"] for r in t["patients"]} for t in (self.first, self.second)]
        self.assertNotEqual(*ids)

    def test_age_18_is_exact_for_every_date_shift(self):
        patient, started = one_answer_patient(self.first)
        birthday = started.replace(year=started.year - 18, day=min(started.day, 28))
        started = birthday.replace(year=birthday.year + 18)
        for born, expected in ((birthday, 1), (birthday + timedelta(1), 0)):  # 18 today, or 18 tomorrow
            tables = alone(self.first, patient)
            tables["patients"][0].update(BIRTHDATE=born.isoformat(), DEATHDATE="")
            for name, when in pipeline.EVENTS.items():  # nothing may happen before the first metformin day
                for r in tables[name]:
                    r[when] = max(r[when], started.isoformat() + r[when][10:])
            for r in tables["medications"][:1]:
                r.update(DESCRIPTION="Metformin 500 MG", START=started.isoformat() + "T08:00:00Z")
            for key in ("%064x" % n for n in range(12)):
                with Folder(tables, key) as db:
                    self.assertEqual(exact(db, **QUESTION), expected, (born, key))

    def test_same_day_and_exactly_5_7_do_not_count(self):
        patient, started = one_answer_patient(self.first)
        later = (started + timedelta(1)).isoformat()
        for day, value, expected in ((started.isoformat(), "8.0", 0), (later, "5.7", 0), (later, "5.8", 1)):
            tables = alone(self.first, patient)
            test = next(r for r in tables["observations"] if r["CODE"] == "4548-4")
            tables["observations"] = [{**test, "DATE": day + "T23:59:59Z", "VALUE": value}]
            with Folder(tables) as db:
                self.assertEqual(exact(db, **QUESTION), expected, (day, value))

    def test_every_row_is_kept_or_logged_and_no_unit_is_mixed(self):
        folder = Folder(self.first)
        with folder as db:
            with open(folder.path / "out" / "rejected_rows.csv", encoding="utf-8", newline="") as f:
                rejected = Counter(r["file"] for r in csv.DictReader(f))
            for name, rows in self.first.items():
                kept = db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                self.assertEqual(len(rows), kept + rejected[name], name)
            mixed = db.execute("SELECT code FROM observations WHERE value IS NOT NULL GROUP BY code "
                               "HAVING count(DISTINCT coalesce(unit, '')) > 1").fetchall()
            self.assertEqual(mixed, [])

    def test_unclosed_quote_loses_only_its_own_line(self):
        folder = Folder(self.first)
        path = folder.path / "conditions.csv"
        lines = path.read_text(encoding="utf-8").splitlines(True)
        lines[5] = '"' + lines[5]
        lines[7] = ",".join('"' + v + '"' for v in lines[7].rstrip("\n").split(",")) + "\n"  # properly quoted: fine
        path.write_text("".join(lines), encoding="utf-8")
        with folder as db:
            self.assertEqual(db.execute("SELECT count(*) FROM conditions").fetchone()[0], len(lines) - 2)

    def test_protein_globulin_and_hba1c_units(self):
        patient, _ = one_answer_patient(self.first)
        tables = alone(self.first, patient)
        base = tables["observations"][0] | {"TYPE": "numeric"}
        cases = [("2885-2", "72.0", "g/dL", 7.2), ("2885-2", "7.2", "g/dL", 7.2), ("2885-2", "20", "g/dL", None),
                 ("10834-0", "2.7", "g/L", 2.7), ("10834-0", "27", "g/L", 2.7), ("4548-4", "39", "mmol/mol", 5.7),
                 ("4548-4", "53", "mmol/mol", 7.0), ("2339-0", "5.5", "mmol/L", 99.1), ("4548-4", "39", "%", None)]
        for code, value, unit, expected in cases:
            tables["observations"] = [base | {"CODE": code, "VALUE": value, "UNITS": unit}]
            with Folder(tables) as db:
                got = db.execute("SELECT value FROM observations").fetchone()
                self.assertEqual(got[0] if got else None, expected, (code, value, unit))

    def test_ids_are_stable_and_change_with_the_key(self):
        ids = []
        for key in ("1" * 64, "1" * 64, "2" * 64):
            with Folder(self.first, key) as db:
                ids.append({r[0] for r in db.execute("SELECT pid FROM patients").fetchall()})
        self.assertEqual(ids[0], ids[1])
        self.assertFalse(ids[0] & ids[2])

    def test_refusal_is_the_same_for_none_and_nine(self):
        with Folder(self.first) as db:
            def refusal(code):
                with self.assertRaises(query.BadQuestion) as problem:
                    query.count_patients(db, diagnosis=[code])
                return str(problem.exception).split(" Did you mean")[0].replace(code, "")

            rare = db.execute("SELECT code FROM conditions GROUP BY code HAVING count(DISTINCT pid) < 10").fetchall()
            self.assertEqual({refusal(code) for (code,) in rare}, {refusal("not in the data")})
            one_person = break_it.one_patient(db)
            for sex in (None, "F"):
                few = query.count_patients(db, **one_person | {"sex": sex})
                none = query.count_patients(db, diagnosis=["Diabetes"], lab=["4548-4 above 9999"], sex=sex)
                self.assertEqual((few["refused"], set(few)), (none["refused"], {"question", "refused"}))
            self.assertTrue(all(row["patients"] >= 10 for kind in ("diagnosis", "drug", "lab") for row in query.codes(db, kind)))

    def test_nonsense_questions_are_turned_away(self):
        with Folder(self.first) as db:
            for bad in ({}, {"min_age": 18}, {"sex": "X"}, {"lab": ["4548-4 above nan"]}, {"lab": ["4548-4 above lots"]},
                        {"lab": ["4548-4 over 5"]}, {"lab": ["above 5"]}, {"drug": [""]}, {"drug": ["lipitor"]},
                        {"drug": ["metformin"], "max_age": 95}, {"drug": ["metformin"], "lab_after_drug": True},
                        {"drug": ["metformin"], "min_age": 60, "max_age": 40},
                        {"drug": ["metformin"], "sex": "F' --"}, {"drug": ["metformin"], "min_age": "18 OR 1=1"}):
                with self.assertRaises(query.BadQuestion):
                    query.count_patients(db, **bad)

    def test_web_address_gives_the_same_answer(self):
        with Folder(self.first) as db:
            server = app.make_server(db, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_address[1]}"
            read = lambda path: json.load(urllib.request.urlopen(url + path, timeout=10))
            with self.assertRaises(OSError):  # a second copy must not start on the same port
                app.make_server(db, server.server_address[1])
            answer = query.count_patients(db, drug=["metformin"], sex="F", min_age=18)
            self.assertEqual(read("/count?drug=metformin&sex=F&min_age=18")["count"], answer["count"])
            self.assertIn("Filipino", read("/languages"))
            self.assertEqual(read("/suggest?kind=drug&text=glucophage")[0]["name"], "metformin")
            self.assertEqual(set(read("/count?diagnosis=diabetes&lab=4548-4+above+9999")), {"question", "refused"})
            for path, code in (("/count?sql=select", 400), ("/count?drug=nothing", 400), ("/count?drug=metformin&min_age=x", 400),
                               ("/patients", 400), (urllib.request.Request(url, headers={"Host": "evil.example"}), 403)):
                with self.assertRaises(urllib.error.HTTPError) as problem:
                    urllib.request.urlopen(path if not isinstance(path, str) else url + path, timeout=10)
                self.assertEqual(problem.exception.code, code)
                problem.exception.close()
            server.shutdown()
            server.server_close()

    def test_folder_problems_are_explained(self):
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(pipeline.DataError):
            pipeline.run(empty, Path(empty) / "out", Path(empty) / "k")
        with tempfile.TemporaryDirectory() as folder:
            for name, rows in self.first.items():  # headers only
                (Path(folder) / f"{name}.csv").write_text(",".join(rows[0]) + "\n", encoding="utf-8")
            with self.assertRaises(pipeline.DataError):
                break_it.run_tests(folder)
            pipeline.run(folder, Path(folder) / "out", Path(folder) / "k")  # empty tables are not an error

    def test_rare_or_long_text_never_reaches_the_clean_file(self):
        tables = copy(self.first)
        note = next(r for r in tables["observations"] if r["TYPE"] == "text") | {"CODE": "note1", "DESCRIPTION": "Note"}
        everyone = [r["Id"] for r in tables["patients"]]
        tables["observations"] += [note | {"VALUE": "Patient John Smith of 12 Elm Street", "UNITS": "null"},
                                   note | {"VALUE": "2019-03-14"}, note | {"VALUE": "John Smith " * 60, "UNITS": "null"}]
        tables["observations"] += [note | {"PATIENT": p, "DATE": "2020-01-01", "VALUE": "Common"} for p in everyone[:10]]
        tables["observations"] += [note | {"PATIENT": p, "DATE": "2020-01-01", "VALUE": "Rare"} for p in everyone[:9]]
        for r in tables["patients"]:
            r.update(BIRTHDATE="1950-01-01", DEATHDATE="")
        with Folder(tables) as db:
            kept = db.execute("SELECT DISTINCT text_value, original_value FROM observations WHERE code = 'note1'").fetchall()
            self.assertEqual(set(kept), {("Common", None), (None, None)})

    def test_a_patients_name_typed_anywhere_never_reaches_our_files(self):
        tables = copy(self.first)
        typed = "Diabetes of patient John Smith, 12 Elm Street, seen at home"
        for name in ("conditions", "medications", "observations"):
            tables[name][0]["DESCRIPTION"] = typed
            tables[name][1]["CODE"], tables[name][2]["CODE"] = "John Smith", "John"
        no_rule = next(r for r in tables["observations"][3:] if r["CODE"] == "QALY")  # its name does not come from rules/labs.csv
        text = next(r for r in tables["observations"][3:] if r["TYPE"] == "text")
        no_rule["DESCRIPTION"] = text["UNITS"] = tables["observations"][3]["UNITS"] = typed
        tables["medications"] += [tables["medications"][3] | {"PATIENT": f"unknown {n}", "DESCRIPTION": "John pills"} for n in range(9)]
        tables["medications"][3]["DESCRIPTION"] = "John pills"  # one real patient and nine that do not exist: still under 10
        folder = Folder(tables)
        with folder as db:
            for table, column in db.execute("SELECT table_name, column_name FROM information_schema.columns WHERE data_type = 'VARCHAR'").fetchall():
                self.assertEqual(db.execute(f'SELECT count(*) FROM "{table}" WHERE "{column}" ILIKE \'%john%\'').fetchall(), [(0,)], (table, column))
            for file in ("report.md", "rejected_rows.csv"):
                self.assertNotIn("john", (folder.path / "out" / file).read_text(encoding="utf-8").lower())
            self.assertGreater(db.execute("SELECT count(*) FROM observations WHERE code = 'QALY'").fetchone()[0], 0)

    def test_extra_columns_cannot_change_anything(self):
        names = ["reason", "unit", "pid", "line", "code", "Height (5'10\")", 'z", (SELECT 1) AS "q']
        tables = {file: [r | {name: "Seen for Zelda Quimby" for name in names} for r in rows] for file, rows in copy(self.first).items()}
        plain, folder = Folder(self.first), Folder(tables)
        with plain as before, folder as after:
            for table in pipeline.FILES:
                rows = f"SELECT * FROM {table} ORDER BY ALL"
                self.assertEqual(before.execute(rows).fetchall(), after.execute(rows).fetchall(), table)
            for file in ("report.md", "rejected_rows.csv"):
                self.assertNotIn("zelda", (folder.path / "out" / file).read_text(encoding="utf-8").lower())

    def test_old_mac_line_endings_lose_nothing(self):
        folder = Folder(self.first)
        with Folder(self.first) as before:
            for name in pipeline.FILES:
                path = folder.path / f"{name}.csv"
                path.write_bytes(path.read_bytes().replace(b"\n", b"\r"))
            with folder as after:
                for table in pipeline.FILES:
                    rows = f"SELECT count(*) FROM {table}"
                    self.assertEqual(before.execute(rows).fetchone(), after.execute(rows).fetchone(), table)

    def test_a_line_break_inside_a_value_loses_nothing(self):
        patient, _ = one_answer_patient(self.first)
        tables = copy(self.first)
        for r in tables["patients"]:
            r["ADDRESS"] = '12 "Old" Street,\n\nFloor 2' if r["Id"] == patient else r["ADDRESS"]
        folder = Folder(tables)
        path = folder.path / "patients.csv"
        path.write_text(path.read_text(encoding="utf-8") + 'x,"never closed\n' + "a,broken,line\n", encoding="utf-8")
        with folder as db, Folder(self.first) as before:
            self.assertEqual(exact(db, **QUESTION), exact(before, **QUESTION))
            self.assertEqual(db.execute("SELECT count(*) FROM patients").fetchone(), before.execute("SELECT count(*) FROM patients").fetchone())
            with open(folder.path / "out" / "rejected_rows.csv", encoding="utf-8") as f:
                self.assertEqual(sum(row["file"] == "patients" for row in csv.DictReader(f)), 2)
            self.assertIn("| patients | FIXED: a value with a line break inside was put back together | 1 |",
                          (folder.path / "out" / "report.md").read_text(encoding="utf-8"))

    def test_blank_drug_name_is_filled_from_its_code(self):
        patient, _ = one_answer_patient(self.first)
        tables = copy(self.first)
        for r in tables["medications"]:
            if r["PATIENT"] == patient:
                r["DESCRIPTION"] = ""
        before, folder = Folder(self.first), Folder(tables)
        expected = check_answer.answer(before.path)
        self.assertEqual(check_answer.answer(folder.path), expected)
        with before, folder as db:
            self.assertEqual(exact(db, **QUESTION), expected)

    def test_a_new_address_does_not_remove_the_patient(self):
        patient, _ = one_answer_patient(self.first)
        tables = alone(self.first, patient)
        tables["patients"].append(tables["patients"][0] | {"ADDRESS": "1 New Street"})
        folder = Folder(tables)
        self.assertEqual(check_answer.answer(folder.path), 1)
        with folder as db:
            self.assertEqual(exact(db, **QUESTION), 1)

    def test_one_sex_cannot_be_subtracted_from_the_total(self):
        tables = copy(self.first)
        have = {r["PATIENT"] for r in tables["conditions"] if r["CODE"] == "44054006"}
        for n, p in enumerate(p for p in tables["patients"] if p["Id"] in have):
            p["GENDER"] = "F" if n < 3 else "M"
        with Folder(tables) as db:
            self.assertIn("count", query.count_patients(db, diagnosis=["diabetes"]))
            for sex in "FM":
                answer = query.count_patients(db, diagnosis=["diabetes"], sex=sex)
                self.assertEqual((answer.get("count"), answer["refused"]), (None, query.ONE_SEX))

    def test_refusals_do_not_reveal_one_patient_with_no_sex_recorded(self):
        tables = copy(self.first)
        have = sorted({r["PATIENT"] for r in tables["conditions"] if r["CODE"] == "44054006"})[:21]
        tables["conditions"] = [r for r in tables["conditions"] if r["CODE"] != "44054006" or r["PATIENT"] in have]
        for p in tables["patients"]:
            p["GENDER"] = "U" if p["Id"] == have[0] else "F" if p["Id"] in have[:11] else "M"
        with Folder(tables) as db:
            both = [query.count_patients(db, diagnosis=["44054006"], sex=sex) for sex in "FM"]
            self.assertEqual([a["refused"] for a in both], [query.ONE_SEX] * 2)
            self.assertNotIn("other sex", query.ONE_SEX)

    def test_blank_type_brand_name_date_in_text_and_equal_units(self):
        tables = copy(self.first)
        base = next(r for r in tables["observations"] if r["CODE"] == "4548-4")
        people = [p["Id"] for p in tables["patients"]][:24]
        def lab(n, **values):
            return base | {"PATIENT": people[n], "DATE": "2015-06-01", "TYPE": "numeric", **values}
        tables["observations"] += [lab(n, CODE="777-7", VALUE="55", UNITS="u", TYPE="") for n in range(12)]
        tables["observations"] += [lab(n, CODE="888-8", VALUE="5", UNITS="mmol/L" if n % 2 else "mg/dL") for n in range(24)]
        dates = ("2020-03-17", "17/03/20", "17 March 2020", "Mar 17", "20200317", "seen in 2020")
        tables["observations"] += [lab(n, CODE="999-9", VALUE=day, UNITS="", TYPE="text") for n in range(24) for day in dates]
        pill = tables["medications"][0]
        tables["medications"] += [pill | {"PATIENT": people[n], "START": "2016-01-01", "CODE": "1", "DESCRIPTION": "Janumet 50/1000 Oral Tablet"} for n in range(12)]
        with Folder(tables) as db:
            self.assertEqual(db.execute("SELECT count(value) FROM observations WHERE code = '777-7'").fetchone()[0], 12)
            self.assertEqual(db.execute("SELECT DISTINCT unit FROM observations WHERE code = '888-8'").fetchall(), [("mmol/L",)])
            self.assertEqual(db.execute("SELECT count(*), count(text_value) FROM observations WHERE code = '999-9'").fetchone(), (144, 0))
            self.assertEqual(db.execute("SELECT DISTINCT drug FROM medications WHERE code = '1'").fetchall(), [("metformin + sitagliptin",)])

    def test_both_programs_agree_on_odd_values(self):
        patient, started = one_answer_patient(self.first)
        test = next(r for r in self.first["observations"] if r["CODE"] == "4548-4") | {
            "PATIENT": patient, "DATE": (started + timedelta(30)).isoformat(), "VALUE": "8.0", "UNITS": "%"}
        for change, expected in (({}, 1), ({"VALUE": "220", "UNITS": "mmol/mol"}, 0), ({"PATIENT": patient + " "}, 1), ({"DATE": test["DATE"] + "xyz"}, 0)):
            tables = alone(self.first, patient)
            tables["observations"] = [test | change]
            folder = Folder(tables)
            self.assertEqual(check_answer.answer(folder.path), expected, change)
            with folder as db:
                self.assertEqual(exact(db, **QUESTION), expected, change)

    def test_earlier_tests_cannot_be_subtracted(self):
        question = {"diagnosis": ["44054006"], "drug": ["metformin"], "lab": ["4548-4 above 5.7"]}
        with Folder(self.first) as db:
            added = exact(db, **question) - exact(db, **question, lab_after_drug=True)
            self.assertTrue(0 < added < 10)   # this folder has the weakness
            self.assertEqual(query.count_patients(db, **question)["refused"], query.EARLIER_TESTS)
            self.assertIn("count", query.count_patients(db, **question, lab_after_drug=True))
            # Any drug with any test: whatever both replies show must not differ by a small number, or one of them is refused.
            # The folder is small, so the limit is 3 here instead of 10.
            compared = 0
            self.enterContext(mock.patch.object(query, "SMALLEST", 3))
            for drug, lab in itertools.product(query.codes(db, "drug")[::3], query.codes(db, "lab")[::3]):
                pair = {"drug": [drug["code"]], "lab": [lab["code"]]}
                every, later = query.count_patients(db, **pair), query.count_patients(db, **pair, lab_after_drug=True)
                if "count" in every:
                    self.assertNotIn("Age", every["summary"])
                    if "count" in later:
                        compared += 1
                        self.assertGreaterEqual(abs(every["count"] - later["count"]), 3)
                        shown = dict(later["summary"].get("Sex", []))
                        self.assertTrue(all(abs(n - shown[sex]) >= 3 for sex, n in every["summary"].get("Sex", []) if sex in shown))
            self.assertGreater(compared, 20)

    def test_people_outside_an_age_range_cannot_be_subtracted(self):
        """Every number shown for an age range, for everyone and for each sex, against the same question with more ages."""
        self.enterContext(mock.patch.object(query, "SMALLEST", 3))   # the folder is small, so the limit is 3 here instead of 10
        compared = refused = 0
        with Folder(self.first) as db:
            def shown(item, low, high):
                ask = lambda sex: query.count_patients(db, **item, min_age=low, max_age=None if high == 90 else high, sex=sex)
                every = ask(None)
                numbers = {"all": every.get("count"), **dict(every.get("summary", {}).get("Sex", []))}
                each = {"Female": ask("F"), "Male": ask("M")}
                return numbers | {name: answer["count"] for name, answer in each.items() if "count" in answer}
            for kind, step in (("diagnosis", 8), ("drug", 8), ("lab", 20)):
                for option in query.codes(db, kind)[::step]:
                    item = {kind: [option["code"]]}
                    for low, high in ((18, 90), (0, 39), (18, 64), (40, 90)):
                        inside = shown(item, low, high)
                        refused += inside["all"] is None
                        for wider in {(0, high), (low, 90), (0, 90)} - {(low, high)}:
                            outside = shown(item, *wider)
                            for group in inside.keys() & outside.keys():
                                if inside[group] and outside[group]:
                                    compared += 1
                                    self.assertNotIn(outside[group] - inside[group], (1, 2), (item, low, high, wider, group))
                            pairs = [{"Female", "all"} <= n.keys() and None not in n.values() and n["all"] - n["Female"] for n in (inside, outside)]
                            if False not in pairs:
                                self.assertNotIn(pairs[1] - pairs[0], (1, 2), (item, low, high, wider, "all minus the women"))
            lab = {"lab": [query.codes(db, "lab")[0]["code"]]}
            for option in query.codes(db, "lab"):  # tests at 35 and at 45 are one patient, in one age range
                young, old, everyone = (exact(db, lab=[option["code"]], **ages) for ages in ({"max_age": 39}, {"min_age": 40}, {}))
                self.assertEqual(young + old, everyone, option)
            self.assertIsNone(query.count_patients(db, **lab)["out_of_about"])  # 100 patients are too few to hide behind rounding
        self.assertGreater(compared, 50)
        self.assertGreater(refused, 5)

    def test_other_spellings_work_and_a_useless_folder_warns(self):
        tables = copy(self.first)
        for p in tables["patients"]:
            p["GENDER"] = {"F": "Female", "M": "male"}[p["GENDER"]]
        for n, r in enumerate(r for r in tables["observations"] if r["CODE"] == "4548-4"):
            r["UNITS"] = ("percent", "%{Hb}")[n % 2]
        tables["patients"] += [{**p, "BIRTHDATE": p["BIRTHDATE"] + " "} for p in tables["patients"][:5]]   # the same people again, one space apart
        tables["conditions"] = [{**r, "CODE": f" {r['CODE']} "} for r in tables["conditions"]]
        folder, wrong = Folder(tables), copy(self.first)
        for r in wrong["observations"]:
            r["UNITS"] = "apples" if r["CODE"] == "4548-4" else r["UNITS"]
        for r in wrong["conditions"]:
            r["CODE"] += ".0"
        expected = check_answer.answer(folder.path)
        with folder as db, Folder(self.first) as same:
            self.assertEqual((exact(db, **QUESTION), exact(same, **QUESTION)), (expected, expected))
            self.assertEqual(db.execute("SELECT count(*) FROM patients WHERE sex = 'unknown'").fetchone()[0], 0)
            self.assertNotIn("CHECK THIS", (folder.path / "out" / "report.md").read_text(encoding="utf-8"))
        folder = Folder(wrong)
        with folder:
            report = (folder.path / "out" / "report.md").read_text(encoding="utf-8")
            self.assertIn("rows of the lab test Hemoglobin A1c were removed", report)
            self.assertIn("codes in conditions end in .0", report)

    def test_a_folder_name_with_brackets_reads_that_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            for name, keep in (("run1", 30), ("run[1]", 12)):
                (Path(temp) / name).mkdir()
                break_it.write({**self.first, "patients": self.first["patients"][:keep]}, Path(temp) / name)
            (Path(temp) / "key").write_text("0" * 64)
            db = query.open_clean(pipeline.run(Path(temp) / "run[1]", Path(temp) / "out", Path(temp) / "key"))
            self.assertEqual(db.execute("SELECT count(*) FROM patients").fetchone()[0], 12)
            db.close()
            with self.assertRaises(pipeline.DataError):
                pipeline.run(Path(temp) / "run1", Path(temp) / "key", Path(temp) / "key")

    def test_no_number_for_one_sex_gives_the_other_away(self):
        with Folder(self.first) as db:
            self.assertEqual(attack.subtract_one_sex(db)[1], 0)
            self.assertNotIn("Age", query.count_patients(db, drug=["metformin"], sex="F").get("summary", {}))
        tables = copy(self.first)
        have = {r["PATIENT"] for r in tables["conditions"] if r["CODE"] == "44054006"}
        for n, p in enumerate(p for p in tables["patients"] if p["Id"] in have):
            p["GENDER"] = "" if n < 3 else "FM"[n % 2]
        with Folder(tables) as db:  # three patients with no sex recorded
            for sex in "FM":
                self.assertIn("refused", query.count_patients(db, diagnosis=["diabetes"], sex=sex))

    def test_id_numbers_typed_as_a_code_are_removed(self):
        tables = copy(self.first)
        for row, typed in zip(tables["conditions"], ("S99912345", "X12345678X", "999-12-3456")):
            row["CODE"] = typed
        with Folder(tables) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM conditions WHERE code IN ('S99912345', 'X12345678X', '999-12-3456')").fetchone(), (0,))

    def test_two_rows_that_disagree_about_a_patient_count_nowhere(self):
        patient, _ = one_answer_patient(self.first)
        tables = alone(self.first, patient)
        tables["patients"].append(tables["patients"][0] | {"BIRTHDATE": "1930-01-01"})
        folder = Folder(tables)
        self.assertEqual(check_answer.answer(folder.path), 0)
        with folder as db:
            self.assertEqual(exact(db, **QUESTION), 0)

    def test_one_odd_row_never_hides_a_known_drug(self):
        tables = copy(self.first)
        tables["patients"] = [r | {"BIRTHDATE": "1950-01-01", "DEATHDATE": ""} for r in tables["patients"][:11]]
        row = tables["medications"][0] | {"START": "2020-01-01T00:00:00Z", "STOP": ""}
        written = ["Camila 28 Day Pack"] * 10 + ["norethindrone"]  # the rules know the brand, not the generic on its own
        tables["medications"] = [row | {"PATIENT": p["Id"], "DESCRIPTION": w} for p, w in zip(tables["patients"], written)]
        with Folder(tables) as db:
            self.assertEqual(db.execute("SELECT DISTINCT drug FROM medications").fetchall(), [("norethindrone",)])

    def test_unknown_drug_in_a_combination_is_kept_and_reported(self):
        for people, name in ((10, "newdrug"), (9, "not named")):  # a rare unknown name is hidden, but the metformin still counts
            tables = copy(self.first)
            tables["patients"] = [r | {"BIRTHDATE": "1950-01-01", "DEATHDATE": ""} for r in tables["patients"][:people]]
            pill = tables["medications"][0] | {"START": "2020-01-01T00:00:00Z", "STOP": "", "DESCRIPTION": "newdrug 50 MG / metformin hydrochloride 500 MG Oral Tablet"}
            tables["medications"] = [pill | {"PATIENT": r["Id"]} for r in tables["patients"]]
            with Folder(tables) as db:
                self.assertEqual(db.execute("SELECT DISTINCT drug FROM medications").fetchall(), [(f"metformin + {name}",)])
                self.assertEqual((exact(db, drug=[name]), exact(db, drug=["metformin"])), (people, people))
                self.assertEqual(db.execute("SELECT rows_affected FROM rules_report WHERE rule LIKE '%a drug not in our lists%'").fetchall(), [(people,)])

    def test_first_metformin_with_a_blank_code_still_counts_as_first(self):
        patient, started = one_answer_patient(self.first)
        tables = alone(self.first, patient)
        drug = next(r for r in tables["medications"] if "metformin" in r["DESCRIPTION"].lower())
        test = next(r for r in tables["observations"] if r["CODE"] == "4548-4")
        day = lambda n: (started + timedelta(n)).isoformat()
        tables["medications"] = [drug | {"CODE": "", "START": day(0), "STOP": ""}, drug | {"START": day(90), "STOP": ""}]
        tables["observations"] = [test | {"DATE": day(30), "VALUE": "8.0"}]
        folder = Folder(tables)
        self.assertEqual(check_answer.answer(folder.path), 1)
        with folder as db:
            self.assertEqual(exact(db, **QUESTION), 1)

    def test_independent_count_agrees_on_a_messy_folder(self):
        patient, started = one_answer_patient(self.first)
        test = next(r for r in self.first["observations"] if r["CODE"] == "4548-4")
        test |= {"PATIENT": patient, "DATE": (started + timedelta(1)).isoformat()}
        for change, expected in (({"VALUE": ""}, 0), ({"VALUE": "39", "UNITS": "mmol/mol"}, 0), ({"VALUE": "48", "UNITS": "mmol/mol"}, 1),
                                 ({"VALUE": "48"}, 0), ({"VALUE": "8", "DATE": "2999-01-01"}, 0), ({"VALUE": "8"}, 1)):
            tables = alone(self.first, patient)
            tables["observations"] = [test | change]
            for name in ("conditions", "medications"):  # the same person again, but missing from patients.csv
                tables[name] += [r | {"PATIENT": "nobody"} for r in tables[name]]
            folder = Folder(tables)
            self.assertEqual(check_answer.answer(folder.path), expected, change)
            with folder as db:
                self.assertEqual(exact(db, **QUESTION), expected, change)

    def test_rerun_while_the_file_is_open_changes_nothing(self):
        patient, _ = one_answer_patient(self.first)
        folder = Folder(self.first)
        with folder:  # keeps the clean file open
            out = folder.path / "out"
            before = {f.name: f.read_bytes() for f in out.iterdir() if f.suffix != ".duckdb"}
            break_it.write(alone(self.first, patient), folder.path)
            try:
                pipeline.run(folder.path, out, folder.path / "secret.key")
            except pipeline.DataError:  # Windows refuses to replace an open file; Mac and Linux allow it
                self.assertEqual(before, {f.name: f.read_bytes() for f in out.iterdir() if f.suffix != ".duckdb"})
            self.assertEqual({f.name for f in out.iterdir()}, {"clinic.duckdb", "report.md", "rejected_rows.csv"})

    def test_find_works_without_the_model(self):
        options = [{"code": str(n), "name": name} for n, name in enumerate(("Diabetes", "Gout", "Not in phrases.csv"))]
        for text, code in (("sugar disease", "0"), ("T2DM", "0"), ("gout", "1"), ("not in phrases", "2")):
            self.assertEqual(find.suggest(options, "diagnosis", text)[0]["code"], code, text)

    def test_names_words_and_codes_ask_the_same_question(self):
        with Folder(self.first) as db:
            counts = {query.count_patients(db, diagnosis=[text])["count"] for text in ("44054006", "Diabetes", " diabetes ")}
            self.assertEqual(len(counts), 1)

    def test_dictionary_adds_brands_but_never_replaces_our_disease_words(self):
        self.assertIn("janumet", find.other_words("drug", "metformin"))
        self.assertIn("binosto", find.other_words("drug", "alendronic acid"))
        self.assertNotIn("swimmer's ear", find.other_words("diagnosis", "Otitis media"))
        self.assertIn("bellyache", find.other_words("diagnosis", "Abdominal pain (finding)"))  # not in phrases.csv

    def test_every_command_survives_a_messy_folder(self):
        """One broken line must not stop the scripts that read the raw files, and every answer must carry the warning."""
        messy = Folder(self.first)
        with open(messy.path / "observations.csv", "a", encoding="utf-8") as f:
            f.write("a,b,c\n" * (len(self.first["observations"]) // 8))
        with open(messy.path / "patients.csv", "a", encoding="utf-8") as f:
            f.write("only-an-id\n")
        with messy as db:
            self.assertTrue(all(break_it.sample(messy.path).values()))
            self.assertGreater(len(attack.real_identifiers(messy.path)[1]), 100)
            answer = query.count_patients(db, **QUESTION)
            self.assertEqual(answer["warning"], query.CHECK_DATA)
            self.assertEqual(answer["count"], check_answer.answer(messy.path))
            self.assertEqual(check_answer.broken, {"observations", "patients"})
        with Folder(self.first) as db:
            self.assertNotIn("warning", query.count_patients(db, **query.RESEARCH_QUESTION))
            with self.assertRaises(query.BadQuestion):  # women plus men would be the exact number of patients
                query.count_patients(db, sex="F")

    def test_every_language_covers_the_whole_page(self):
        page = app.PAGE.read_text(encoding="utf-8")
        used = re.findall(r'data-t>([^<]+)<', page) + [json.loads(f'"{text}"') for text in re.findall(r'\bt\("((?:[^"\\]|\\.)*)"', page)]
        used += [text for step in re.findall(r'^  \["[^"]*", "(.*?)", "(.*?)"\],$', page, re.M) for text in step]
        used += [query.REFUSED, query.ONE_SEX, query.EARLIER_TESTS, query.AGE_RANGE, query.CHECK_DATA]
        self.assertGreater(len(used), 40)
        for name, language in json.loads(app.LANGUAGES.read_text(encoding="utf-8")).items():
            self.assertEqual([text for text in used if re.sub(r"\d+", "#", text) not in language["words"]], [], name)
            for english, other in language["words"].items():  # # is a number and {} is a name: none may go missing
                self.assertEqual((english.count("#"), english.count("{}")), (other.count("#"), other.count("{}")), other)

    def test_several_items_must_all_match(self):
        """Compare with plain Python sets, one set of patients per item."""
        with Folder(self.first) as db:
            who = lambda sql: {p for (p,) in db.execute(sql).fetchall()}
            drug = "SELECT pid FROM medications WHERE list_contains(string_split(drug, ' + '), '{}')"
            expected = (who("SELECT pid FROM conditions WHERE code = '44054006'") & who(drug.format("metformin")) & who(drug.format("lisinopril"))
                        & who("SELECT pid FROM observations WHERE code = '4548-4' AND value > 5.7")
                        & who("SELECT pid FROM observations WHERE code = '8480-6' AND value >= 120 AND value < 140"))
            got = exact(db, diagnosis=["44054006"], drug=["metformin", "lisinopril"], lab=["4548-4 above 5.7", "8480-6 at least 120 below 140"])
            self.assertEqual(got, len(expected))
            self.assertGreater(got, 0)

    def test_every_way_of_counting_age_matches_plain_python(self):
        with Folder(self.first) as db:
            tests = db.execute("SELECT pid, age, value, date FROM observations WHERE code = '4548-4'").fetchall()
            taken = db.execute("SELECT pid, age_at_start, drug, start_date FROM medications").fetchall()
            ill = db.execute("SELECT pid, age_at_start FROM conditions WHERE code = '44054006'").fetchall()
            start = lambda drug: {p: min((d, a) for q, a, name, d in taken if q == p and drug in name.split(" + "))
                                  for p in {q for q, _, name, _ in taken if drug in name.split(" + ")}}
            metformin, lisinopril = start("metformin"), start("lisinopril")
            started_both = {p: max(metformin[p], lisinopril[p]) for p in metformin.keys() & lisinopril.keys()}
            first_ill = {p: min(a for q, a in ill if q == p) for p, _ in ill}
            high = [(p, a) for p, a, v, _ in tests if v and v > 5.7]
            first_high = {p: min(a for q, a in high if q == p) for p, _ in high}
            both = {"drug": ["metformin", "lisinopril"], "lab": ["4548-4 above 5.7"], "lab_after_drug": True}
            later = lambda first: {p for p, _, v, d in tests if v and v > 5.7 and p in first and d > first[p][0]}
            for filters, expected in (
                    ({"lab": ["4548-4 above 5.7"], "min_age": 40, "max_age": 60}, {p for p, a in first_high.items() if 40 <= a <= 60}),
                    ({"diagnosis": ["44054006"], "max_age": 45}, {p for p, a in first_ill.items() if a <= 45}),
                    ({"drug": ["metformin"], "min_age": 40}, {p for p, (_, a) in metformin.items() if a >= 40}),
                    (both, later(started_both)), ({**both, "min_age": 40}, {p for p in later(started_both) if started_both[p][1] >= 40})):
                self.assertEqual(exact(db, **filters), len(expected), filters)
            # The order of the words never changes an answer, or two orders could be subtracted.
            q = lambda **filters: query.count_patients(db, **filters)
            for kind in ("drug", "lab", "diagnosis"):
                for one, two in itertools.combinations([o["code"] for o in query.codes(db, kind)][:8], 2):
                    for more in ({"min_age": 40}, {"lab_after_drug": True, "lab": ["4548-4"]} if kind == "drug" else {}):
                        first, second = q(**{kind: [one, two]}, **more), q(**{kind: [two, one]}, **more)
                        first.pop("question"), second.pop("question")
                        self.assertEqual(first, second)

    def test_small_age_groups_join_their_neighbour(self):
        ages = lambda *groups: [("F", age) for age, n in groups for _ in range(n)]
        q = {"sex": None, "age_at": "drug", "from_age": 0, "to_age": 90}
        for rows, expected in ((ages((20, 30), (50, 30), (70, 6)), [("39 or under", 30), ("40 or over", 36)]),
                               (ages((5, 1), (20, 30), (50, 12), (70, 12)), [("39 or under", 31), ("40 to 64", 12), ("65 or over", 12)]),
                               (ages((20, 9), (50, 9)), None), (ages((20, 40)), None)):
            self.assertEqual(query.summarise(rows, q).get("Age"), expected)

    def test_summary_never_shows_a_small_group(self):
        """Random questions: every group shown has 10 or more people, and the groups add up to the total."""
        pick, shown = random.Random(1), 0
        with Folder(self.first) as db:
            names = {kind: [o["code"] for o in query.codes(db, kind)] for kind in ("diagnosis", "drug", "lab")}
            for _ in range(150):
                kind = pick.choice(list(names))
                low = pick.choice([None, 0, 18, 30, 65])
                answer = query.count_patients(db, **{kind: [pick.choice(names[kind])]}, min_age=low, sex=pick.choice([None, None, "F"]),
                                              max_age=pick.choice([None, 65, 80, 89]))
                for groups in answer.get("summary", {}).values():
                    shown += 1
                    self.assertGreaterEqual(min(n for _, n in groups), 10)
                    self.assertEqual(sum(n for _, n in groups), answer["count"])
        self.assertGreater(shown, 20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    args, rest = parser.parse_known_args()
    DATA = args.data
    unittest.main(argv=[sys.argv[0]] + rest, verbosity=2)
