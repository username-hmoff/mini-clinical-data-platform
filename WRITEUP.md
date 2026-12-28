# Tally: a mini clinical data platform

**Answer: 66 patients.** Two programs agree on this data: the private query tool, and a plain Python count of the raw files.

## Design

The program cleans the raw files and writes a new database without names or ID numbers. People can only ask for counts, on a local search page or by command.
Counts under 10 are refused.

- **Bad rows.** Exact repeats (1,249 lab rows), impossible dates, unknown patients and unknown units are removed, each logged with its line and reason.
  If more than 1 in 10 rows of a file or test are lost, every answer carries a warning.
  Near-repeats stay: they may be real second prescriptions.
- **Dates and blanks.** Some files have dates, others timestamps. I keep the calendar date as written, because the question compares days.
  A date like 3/1/2014 could be January or March, so that row goes. A blank stop date (33,826 rows) means ongoing, so it stays. A blank lab value goes.
- **Medical units.** 12,773 total protein results said g/dL with values of 60 to 80, when
  [6.0 to 8.3 is normal](https://medlineplus.gov/ency/article/003468.htm). They are g/L, so I divide by 10. Globulin had the right number
  but the wrong label. Original values are kept.
- **Drug names.** "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet" becomes metformin, using `rules/drugs.csv` and official brand names. A pill with two drugs counts for both.
- **Privacy.** Names, addresses and ID numbers are left out, and each patient gets one made-up ID. Typed text is kept only if 10 patients share the same
  wording. Each patient's event dates move by one number of days in every file, so the order of events and the answer stay the same. Age is worked out first, because a shift can move a birthday.
- **Breaking it on purpose.** `break_it.py` feeds in 13 bad inputs and shows each response.

## My own feature: attacking what comes out

The brief tests what goes in. This tests what a curious person could learn from what comes **out**. The idea grew from the brief's warning about several questions
that together reveal one person. Claude suggested a script that tries it, `attack.py`, and I kept it as the main feature. City, race, sex and birth date together made 1,472 of 3,539 people unique, so only sex is left. If someone stole the clean file, sex, one diagnosis and exact
age would still single out 1,794 people. With four age groups it would be 73, but exact ages could not be asked. I kept them, so researchers get the query tool, never the file.

## Several questions that together reveal one person

Two allowed counts can be subtracted: everyone minus the men is the women. So one sex is counted only if every sex group has 10 or more, and with no age split. The later-day box is guarded the same way. An age range is refused if 1 to 9 matching people fall outside it: "39 or under" minus "18 to 39" had shown a few children.
Other pairs still work. Raising the research question's lowest age by one year gave a group under 10 in 15 of 20 pairs. A refusal is also a clue. So a real system should log questions across all users, who may share answers; check each new
question against combinations of all earlier answers, not only pairs; add small noise that is the same each time; and stop after a set number of questions.

## Limits, and what I left out

- This is not full HIPAA de-identification: in a stolen file, ages beside shifted dates also narrow down the shifted birth date.
  A broken patient row is removed, and its records go with it.
  An ID number typed as a rare code or a lab value cannot be told apart, so it stays in the private file. The query tool never shows it.
- **Left out:** logins and hosting, because the page runs on one computer; patient rows, because one row can identify someone; and blocking every
  pair of questions, because that needs a record of who asked what.

## AI log

**Used for** (Claude Code): planning, most of the code and tests, checking units, everyday phrases, translations, and reviews by a second model.
**My part:** choosing the problem and who it is for, the rules of the search page (age ranges, the under-10 message, export), asking for the medical check, and
deciding what to keep.
**Inside the product:** a small model (MiniLM) helps match typed words to medical names. It never cleans or counts data, and the person picks each match.
No expert has checked the phrases or translations.

| What AI got wrong | What I changed |
|---|---|
| Suggested showing patients left at each step, which reveals a group under 10 by subtraction | Rejected |
| Missed the total protein error, because every label looked consistent | Found after I asked for a medical check |
| Let typed text through: rare answers, then descriptions, then an extra column copied into the report | Three reviews found it. Removed and tested |
| Protected totals from subtracting one sex, but the age split, the wording of refusals, the later-day box, the order of two drugs, age ranges and ages at lab tests still leaked | Six reviews found it. All fixed and tested |
| Left one search option unchecked, so it could carry database code and read private files | A review found it. That option is gone |
