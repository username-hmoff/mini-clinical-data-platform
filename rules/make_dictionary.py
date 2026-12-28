"""How rules/dictionary.csv was made. You only need this to refresh it: the file is already here.

    python rules/make_dictionary.py <MedlinePlus topics zip> <RxNorm prescribable zip>

Both are free downloads from the U.S. National Library of Medicine:
  https://medlineplus.gov/xml.html                                          compressed health topic XML (2026-12-26 used)
  https://www.nlm.nih.gov/research/umls/rxnorm/docs/rxnormfiles.html        Current Prescribable Content (2026-12-07 used)
"""
import csv
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree


def diseases(path):
    """Each English health topic with its "also called" names. (Its "see" names are looser, so they are left out.)"""
    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as f:
        for topic in ElementTree.parse(f).getroot():
            others = [a.text for a in topic.findall("also-called") if a.text]
            if topic.get("language") == "English" and others:
                yield "diagnosis", topic.get("title"), others


SAME = {"alendronate": "alendronic acid", "insulin, regular, human": "insulin regular"}  # RxNorm's name: ours


def drugs(path):
    """Each ingredient with the brand names sold in the U.S. that contain it."""
    with zipfile.ZipFile(path) as z:
        rows = lambda name: (line.decode("utf-8").split("|") for line in z.open(f"rrf/{name}.RRF"))
        names = {r[0]: (r[12], r[14]) for r in rows("RXNCONSO") if r[11] == "RXNORM" and r[12] in ("IN", "BN")}
        brands = {}
        for r in rows("RXNREL"):
            (kind, ingredient), (other, brand) = names.get(r[0], ("", "")), names.get(r[4], ("", ""))
            if (kind, other) == ("IN", "BN"):
                brands.setdefault(SAME.get(ingredient, ingredient), set()).add(brand)
    return (("drug", ingredient, sorted(b)) for ingredient, b in sorted(brands.items()))


if __name__ == "__main__":
    with open(Path(__file__).with_name("dictionary.csv"), "w", encoding="utf-8", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["kind", "name", "phrases"])
        for kind, name, others in [*diseases(sys.argv[1]), *drugs(sys.argv[2])]:
            out.writerow([kind, name.lower(), "|".join(o.lower() for o in others if "|" not in o)])
