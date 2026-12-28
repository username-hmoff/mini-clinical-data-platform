# Tally: a mini clinical data platform

![The home screen](screenshots/1-home.jpg)

Tally turns four raw patient files into one clean, private dataset, then answers "how many patients...?" without
showing any patient. Built for Problem 3 of the Dumroo Hackathon 2026.

**Research question:** how many patients aged 18 or over when they started metformin, with type 2 diabetes,
had at least one HbA1c above 5.7% after their first metformin date? **Answer: 66.**

[WRITEUP.md](WRITEUP.md) is the one-page design, limits and AI log. [GUIDE.md](GUIDE.md) explains the search page step by step.

## Set up

You need Python 3.11 or newer and the hackathon data, unzipped anywhere outside this folder.

```
python -m venv .venv
.venv\Scripts\activate            (Mac or Linux: source .venv/bin/activate)
pip install -r requirements.txt
```

## Run

One command cleans any folder that has the same four files:

```
python pipeline.py --data path/to/coherent-clinical-data-csv
```

It takes about 15 seconds on a laptop and writes to `out/`: the clean data, a report of every rule and how many
rows it touched, and a list of every removed row with the reason.

| Then try | What it does |
|---|---|
| `python query.py --question` | Answers the research question |
| `python app.py` | Opens the search page for researchers at `http://127.0.0.1:8000` |
| `python query.py --drug lisinopril --lab "6298-4 above 5.0" --lab-after-drug` | Answers your own question: on lisinopril, later potassium above 5.0 |
| `python query.py --list drug` | Shows what you can ask about (also `diagnosis`, `lab`) |
| `python check_answer.py --data <folder>` | Counts the answer a second way, from the raw files with plain Python |
| `python break_it.py --data <folder>` | Feeds in 13 bad inputs and shows each response (12 on a very small folder, and it says so) |
| `python attack.py --data <folder>` | Attacks our own output and shows which attacks still work (about 40 seconds) |
| `python test_pipeline.py --data <folder>` | Runs the automatic tests (about 4 minutes) |

### What the cleaning does, and why

Every row read is either kept or listed in `out/rejected_rows.csv` with its line number and reason. `out/report.md` has every rule, and starts with **CHECK THIS** if most of a file or lab test could not be used. The main ones on the hackathon data:

| What we found | What we do | Why | Rows |
|---|---|---|---:|
| Exact copy of an earlier row | Remove, log | It is the same result written twice | 1,249 |
| Same drug and start time, but another visit or cost | Keep, report | It may be a real second prescription. It cannot change a count of patients | 8,548 |
| Some files have dates, others full timestamps | Keep the calendar date as written | The question compares days, and changing time zones could move a test to another day | 1,850,370 |
| Blank stop date | Keep, report | It means still ongoing, not missing | 33,826 |
| Blank lab value, impossible date, unknown patient | Remove, log | It cannot be placed in time, or belongs to nobody we know | 0 |
| Drug written as brand, dose and form | Replace with the generic name | "Glucophage" and "metformin" must count as one drug | 371,210 |
| Total protein labelled g/dL with values of 60 to 80 | Divide by 10 | Those are g/L values: 6.0 to 8.3 g/dL is normal | 12,773 |
| Globulin with the right number but the wrong unit | Fix the label | Dividing it would make a normal result impossible | 12,773 |

### The search page

![An answer on the search page](screenshots/3-answer.jpg)

The home screen explains the tool and starts a short click-through tour. [GUIDE.md](GUIDE.md) explains every box. The page comes in 12 languages: English,
Spanish, Chinese, Arabic, French, Russian, Portuguese, Hindi, German, Japanese, Indonesian and Filipino. Medical words are typed in English.

Pick at least one disease, drug or lab test, then add age and sex if you need them. Everyday words work ("sugar disease"), and you pick from the closest matches.
A comma separates two items, and patients must match all of them. For age, leave one box blank for "and over" or "and under", or type the same
number twice for one exact age. The answer comes with a split by sex and age, and Export saves it as a small file.

The page runs only on your computer. It never shows patients, and it does not save what you type. Under 10, the number is not sent to the page
at all and Export is off. In the summary, a group under 10 is joined with its neighbour or left out.
An age range is refused if 1 to 9 matching people fall outside it, because subtracting would show them.

`app.py` has three addresses besides the page: `/suggest` (matches for a word), `/count` (the same checks as `query.py`) and `/languages` (the translations).

The research question looks for the codes the brief gives: 44054006 for diabetes and 4548-4 for HbA1c. A hospital that uses other codes
(such as E11.9) must ask with its own.

Counts under 10 are refused, so on a very small folder the research question may be refused too. That is correct.

## Optional: better word matching

```
pip install -r requirements-ai.txt
python find.py diagnosis "sugar disease"
```

This adds a small language model (all-MiniLM-L6-v2, 91 MB, downloaded once on first use) to the search page and to `find.py`.
It only sees the names of diagnoses, drugs and tests. It never sees a patient record, and never cleans or counts anything.
Without it, both use `rules/phrases.csv` and simple word matching, and everything else works the same.

`rules/phrases.csv` holds everyday words for each name. After each run, `out/report.md` lists names that have none yet, so
another hospital knows what to add. AI wrote and checked these phrases. A clinician should check them before real use.
`rules/dictionary.csv` adds official U.S. drug brand names, and other names for diseases we have no phrases for. Cleaning uses its brand names too.
AI also wrote the translations, so a speaker of each language should check them.

## Files

| File | Job |
|---|---|
| `pipeline.py` | Load, check, clean, hide identities, shift dates, write |
| `query.py` | The only way to get a number out |
| `app.py`, `page.html` | The search page, using the same functions as `query.py` |
| `find.py` | Matches everyday words to the names in the data |
| `rules/units.csv` | Unit fixes and conversions, each with its reason |
| `rules/labs.csv` | The one unit and the possible range for important tests |
| `rules/drugs.csv` | Words in drug descriptions and their generic names |
| `rules/phrases.csv` | Everyday words, abbreviations and brand names for `find.py` |
| `rules/dictionary.csv` | Official names from MedlinePlus and RxNorm, made by `rules/make_dictionary.py` |
| `languages.json` | The page's text in other languages |

## Keep private

`private/secret.key` is made on the first run. It decides every made-up ID and date shift, so never share it.
Delete it to get a completely new set of IDs. Git ignores it, along with the data and everything in `out/`.

Data: [Coherent Data Set](https://registry.opendata.aws/synthea-coherent-data/), MITRE, CC BY 4.0. All patients are synthetic.
This is a counting tool, not medical advice.

Other disease names: Courtesy of MedlinePlus from the National Library of Medicine. Brand names: RxNorm. This product uses publicly available data courtesy
of the U.S. National Library of Medicine (NLM), National Institutes of Health, Department of Health and Human Services; NLM is not responsible for the
product and does not endorse or recommend this or any other product.
