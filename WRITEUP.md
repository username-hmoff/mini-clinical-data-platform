# Write-up: Tantos, a mini clinical data platform

**Answer: 66 patients.** Two separate programs agree: the private query tool, and a plain Python count of the raw files.

## Design

Raw files are checked, cleaned, given made-up IDs and shifted dates in memory, then written to a new file. People can only
ask for counts, and counts under 10 are refused. Researchers use a local search page (`app.py`) that takes everyday words.

- **Cleaning.** Exact repeats are removed (1,249 lab rows).
  Impossible dates, unknown patients and unknown units are removed and logged by line number and reason. `out/report.md` counts every rule.
- **Medical units.** 12,773 total protein results said g/dL with values of 60 to 80, when
  [6.0 to 8.3 is normal](https://medlineplus.gov/ency/article/003468.htm). They are g/L, so we divide by 10. Globulin had the opposite fault: right number, wrong label. Originals are kept.
  Odd values we cannot prove wrong are flagged, not changed. In a real hospital, the lab should confirm each fix.
- **Privacy.** One made-up ID replaces the name, address and all ID numbers. We also drop city, race and birth date: with sex, they
  made 1,472 of 3,539 people unique. Typed text shared by under 10 patients is removed. Age is worked out before shifting, because a shift can turn an 18-year-old into a 17-year-old.
- **Our own feature.** `attack.py` attacks our own output.

## Several questions that together reveal one person

Two allowed counts can be subtracted. "Above 5.7" and then "5.7 or more" leaves a group of under 10, and our own attack proves it.
A real system should log each person's questions, refuse results within 10 of an earlier one, limit how many are asked, and add small random noise.

## Limits, and what we left out

- The subtraction attack works today. And the clean file is private, not anonymous: ages and gaps between dates can still single
  people out if it is stolen. So researchers get the query tool, never the file. This is not full HIPAA de-identification.
- A line break inside a value breaks that row, and a broken patient row takes its records with it.
- Left out: logins, cloud hosting, and any view of patient rows.

## AI log

**Used for:** planning, writing most of the code and tests, checking medical units, and a review by a second AI model.

| What AI got wrong | What changed |
|---|---|
| Suggested showing patients left at each step, which reveals a group under 10 by subtraction | Rejected |
| Missed the total protein error, because every label looked consistent | Found after I asked for a medical check |
| Used a CSV reader that silently lost half a test file after one stray quote | Our bad-input tests caught it. Loader replaced |
| Kept rare typed text: first rare answers, then the longest description, where a name could hide | Two reviews found it. Now removed, and tested |
| Left one search option unchecked, so it could carry database code and read private files | The same review found it. Now checked, tested, and file access is off |

**Inside the product:** the search box turns "sugar disease" into diabetes and offers three choices. On 150 phrases from a separate AI,
MiniLM alone found the right one for 106. With a list of about 3,000 everyday phrases it found 145, better than training MiniLM on that
list (133). For names with no phrases it found 34 of 49, or 39 with official names from MedlinePlus and RxNorm.
AI wrote the phrases and translations; no expert has checked them.
Chat models were left out: one turned "above 5.7" into "5.7 or more". AI never cleans or counts data.
