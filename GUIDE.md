# How to use Tally

The page has its own short tour: open it and press **Take the tour**. This guide covers the same steps, plus setup and what to do when something goes wrong.

There are two kinds of user:

- **Data staff** clean the hospital's files once, on their own computer (steps 1 and 2).
- **Researchers** use the search page (steps 3 to 6). They never see the raw files or any patient.

## 1. Set up (once)

You need Python 3.11 or newer. In this folder:

```
python -m venv .venv
.venv\Scripts\activate            (Mac or Linux: source .venv/bin/activate)
pip install -r requirements.txt
pip install -r requirements-ai.txt      (optional: better word matching, downloads a 91 MB model on first use)
```

## 2. Clean the data

Put `patients.csv`, `conditions.csv`, `medications.csv` and `observations.csv` in one folder outside this one, then run:

```
python pipeline.py --data path/to/that/folder
```

Read `out/report.md` afterwards. It shows how many rows were kept, fixed and removed, and why. To use new files, close the search page and run
the same command again.

## 3. Open the search page

```
python app.py
```

Open the address it prints, normally `http://127.0.0.1:8000`. It works only on this computer. Press Ctrl+C in the terminal to stop it.
You land on the home screen. Press **Start searching** to go to the search page, and click the name at the top to come back.
The page opens in English. The language button at the top has a search box and 12 languages, and your choice lasts until you close the tab. Medical words still need to be typed in English.

## 4. Fill in the boxes

Use only the boxes you need. At least one disease, drug or lab test is required.

| Box | How it works | Example |
|---|---|---|
| Disease | Type medical or everyday words, then pick a match | `sugar disease` finds Diabetes |
| Drug | Generic or brand names, then pick a match | `glucophage` finds metformin |
| Lab test | Pick a match, then set a limit if you want one | Hemoglobin A1c, above, 5.7 |
| Later-day box | Appears, already ticked, when you pick a drug and a test. Keeps only tests after the day of the first dose | |
| Age | See below | |
| Sex | Any, Female or Male | |

A brand name finds its ingredient, and the count includes everyone who took that ingredient. `janumet` finds metformin and counts everyone on metformin,
not only people on Janumet.

Two items in one box: type a comma between them (`diabetes, hypertension`) and pick a match for each. Patients must match **all** of them.
With two drugs, "first dose" means the day the patient had started both. The order you pick them in changes nothing.

| Age from | Age to | Means |
|---|---|---|
| 18 | blank | 18 or over |
| blank | 45 | 45 or under |
| 40 | 60 | 40 to 60 |
| 45 | 45 | exactly 45 |
| 90 | blank | everyone 90 or over, who are kept as one group |

Age is taken at the first dose if you picked a drug. If not, it is taken at the lab test, or else when the disease was first recorded. The line below the
boxes always says which.

## 5. Read the answer

Press **Search**. You get the number, drawn as tally marks, what was counted, and a split by sex and age.

- **"Fewer than 10 patients match, or none do"** is not an error. A small group could point to one person, so the number stays hidden.
- **One sex is refused** when any group in the split by sex has under 10 people, because subtracting from the total would give their number away. An answer for one sex has no age split for the same reason.
- **The later-day box starts ticked.** Without it the page often refuses, because earlier tests add under 10 people and subtracting would show them. When it does answer, the age split is left out.
- **"Try other ages"** means a few people fall just outside your age range. Subtracting two answers would show them, so choose a wider range or no age.
- **No age groups** are shown for a lab test with an age range and no drug, because one patient can have the test at several ages.
- **Age groups change** when one has under 10 people. It is joined with its neighbour, or the split is left out.
- **"If none fits, it is not in this data"**: the page always shows its closest three, even for something it does not have. Pick only a real match.

Try the hackathon question: Diabetes, metformin, Hemoglobin A1c above 5.7, the later-day box ticked, age from 18. The answer is 66.

## 6. Save it

**Export** saves the question, the numbers and the date as a small file that opens in Excel. It never holds patient records. The button is grey when the
number is hidden.

## Without the page

```
python query.py --diagnosis diabetes --drug metformin --lab "4548-4 above 5.7" --lab-after-drug --min-age 18
python query.py --lab "8480-6 at least 120 below 140"      (a range: two limits on one test)
python query.py --list lab                                 (what you can ask about)
python find.py lab "three month sugar"                     (find a code from everyday words)
```

## Using it at another hospital

- **New names:** `out/report.md` lists names that have no everyday words yet. Add them to `rules/phrases.csv`, one row per name, with `|` between the words.
- **New units:** add a line to `rules/units.csv`. A lab should confirm each rule.
- **New language:** copy one block in `languages.json` and translate the right-hand side. Keep `#` and `{}` where they are: they stand for a number and a name.

## If something goes wrong

| Message | What to do |
|---|---|
| No clean data yet | Run step 2 first |
| clinic.duckdb is open in another program | Close the search page (Ctrl+C), then clean again |
| Port 8000 is in use | `python app.py --port 8001` |
| The program is not running | Start `python app.py` again and reload the page |
| Word matching only | Optional. Install `requirements-ai.txt` for better matches |
