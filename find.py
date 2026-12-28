"""Find the right code from everyday or medical words.

    python find.py diagnosis "sugar disease"
    python find.py drug "blood thinner"

It suggests three. A person picks one, because a model will also offer its best guess for things that are not
in the data. It only ever sees the names of diagnoses, drugs and lab tests: no patient records or dates.
"""
import argparse
import csv
import difflib
import functools
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODEL = "sentence-transformers/all-MiniLM-L6-v2"  # 91 MB, Apache 2.0, works offline after the first download


def load_model():
    """The small language model, or None if the optional install was skipped or it cannot be downloaded."""
    try:
        from fastembed import TextEmbedding
        return TextEmbedding(MODEL, cache_dir=str(HERE / "models"))
    except (ImportError, OSError, ValueError):
        return None


def plain_name(name):
    return " ".join(re.sub(r" \((disorder|finding|situation)\)$| \[.*?\]", "", name).lower().split())


@functools.cache
def read_words(file):
    with open(HERE / "rules" / file, encoding="utf-8", newline="") as f:
        return {(row["kind"], row["name"]): row["phrases"].split("|") for row in csv.DictReader(f)}


@functools.cache
def official_diseases():
    """Every name of a disease in the official dictionary, pointing to all its other names."""
    return {name: [title, *others] for (kind, title), others in read_words("dictionary.csv").items() if kind == "diagnosis"
            for name in (title, *others)}


@functools.cache
def other_words(kind, name):
    """Everyday words, abbreviations and brand names for one name in the data.

    Ours come first. Official brand names are added for every drug. Official disease names are only used when
    we have none of our own, because they are broader: "swimmer's ear" is listed under middle ear infections.
    """
    ours = read_words("phrases.csv").get((kind, name), [])
    if kind == "drug":
        return ours + read_words("dictionary.csv").get((kind, name.lower()), [])
    return ours or (official_diseases().get(plain_name(name), []) if kind == "diagnosis" else [])


@functools.lru_cache(maxsize=8)
def name_vectors(model, names):
    return list(model.embed(list(names)))


def words(text):
    return set(re.findall(r"\w+", text.lower()))


def overlap(a, b):
    """How much two sets of words share: 1 is identical, 0 is nothing."""
    return len(a & b) / max(1, len(a | b))


def suggest(options, kind, text, model=None, top=3):
    """The closest few options, best first."""
    wanted, names = words(text), tuple(plain_name(o["name"]) for o in options)
    if model:
        target = next(iter(model.embed([text.lower()])))
        likeness = [float(v @ target) for v in name_vectors(model, names)]
    else:
        likeness = [difflib.SequenceMatcher(None, text.lower(), n).ratio() for n in names]
    scores = []
    for option, name, score in zip(options, names, likeness):
        shared = max(overlap(wanted, words(p)) for p in [name] + other_words(kind, option["name"]))
        # Only a real match counts, so a name with no phrases yet is not pushed out by weak ones.
        scores.append(score + (0.5 * shared if shared >= 0.5 else 0))
    order = sorted(range(len(options)), key=lambda i: scores[i], reverse=True)
    return [options[i] for i in order[:top]]


def main():
    import query  # here, because query.py uses this file too
    parser = argparse.ArgumentParser(description="Find a code from everyday words.")
    parser.add_argument("kind", choices=["diagnosis", "drug", "lab"])
    parser.add_argument("text")
    args = parser.parse_args()
    if not args.text.strip():
        sys.exit("Type a word or phrase to look for")
    model = load_model()
    if not model:
        print("(Word matching only. For better matches: pip install -r requirements-ai.txt)")
    for n, option in enumerate(suggest(query.codes(query.open_clean(), args.kind), args.kind, args.text, model), 1):
        print(f"{n}. {option['name']}   ->   --{args.kind} \"{option['code']}\"")
    print("Check these before you use one. If none fits, it may not be in the data.")


if __name__ == "__main__":
    main()
