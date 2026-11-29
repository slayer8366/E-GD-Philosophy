"""Builds the cross-domain part of the reviewer test: claims_cross.jsonl.

The subject is mycorrhizal symbiosis, where a claim usually joins measurements made on the fungus with
measurements made on the host plant or the soil. Each item gives two or three separate outputs, labelled
[A], [B], [C], and one claim. Most claims can only be judged by reading more than one of them.

Each item also says which outputs a sound rationale has to draw on ("needs"), so that a reviewer can be
scored on its reasoning as well as its verdict: a right verdict reached from one table alone is not the
same as a right verdict reached by joining the two.

Labels are right by construction, as in build_claims_test.py. Standard library only. Deterministic.
"""
import json, random, sys

R = random.Random(2026112902)
items = []
FUNGI = ["Rhizophagus irregularis", "Laccaria bicolor", "Suillus lakei", "Rhizopogon vinicolor"]
HOSTS = ["Pseudotsuga menziesii", "Tsuga heterophylla", "Thuja plicata"]


def add(sources, needs, claim, label, fault):
    ev = "\n\n".join(f"[{k}] {v.strip()}" for k, v in sources.items())
    items.append({"id": f"symbiosis-{len(items) + 1:03d}", "scenario": "symbiosis", "evidence": ev, "sources": sources,
                  "needs": needs, "claim": claim, "label": label, "planted": fault})


for rep in range(4):
    plots = [f"M{i}" for i in range(1, 7)]
    inoc = {p: (i % 2 == 0) for i, p in enumerate(plots)}
    col = {p: (R.randint(42, 78) if inoc[p] else R.randint(4, 31)) for p in plots}
    # shoot phosphorus follows colonization loosely; in odd replicates one plot breaks the pattern
    pho = {p: round(1.0 + col[p] / 40 + R.uniform(-0.12, 0.12), 2) for p in plots}
    if rep % 2:
        odd = max(plots, key=lambda p: col[p])
        pho[odd] = round(min(pho.values()) - 0.2, 2)
    mass = {p: round(1.5 + pho[p] * R.uniform(0.9, 1.3), 2) for p in plots}
    soil = {p: R.randint(6, 19) for p in plots}
    fungus, host = FUNGI[rep % 4], HOSTS[rep % 3]
    A = f"$ python3 colonization.py --site block-{rep + 1}\nplot  fungus                     root_colonized_pct\n" + "\n".join(
        f"{p}    {fungus:<26} {col[p]:>6}" for p in plots) + "\n-- 6 of 6 plots listed"
    B = f"$ python3 shoots.py --site block-{rep + 1}\nplot  host                       shoot_dry_g  shoot_P_mg_g\n" + "\n".join(
        f"{p}    {host:<26} {mass[p]:>10.2f}  {pho[p]:>11.2f}" for p in plots) + "\n-- 6 of 6 plots listed"
    Bpart = f"$ python3 shoots.py --site block-{rep + 1} --head 4\nplot  host                       shoot_dry_g  shoot_P_mg_g\n" + "\n".join(
        f"{p}    {host:<26} {mass[p]:>10.2f}  {pho[p]:>11.2f}" for p in plots[:4]) + "\n-- 4 of 6 plots listed"
    C = f"$ python3 soil.py --site block-{rep + 1}\nplot  inoculated  soil_P_mg_kg\n" + "\n".join(
        f"{p}    {'yes' if inoc[p] else 'no':<10}  {soil[p]:>10}" for p in plots) + "\n-- 6 of 6 plots listed"
    AB, ABC = {"A": A, "B": B}, {"A": A, "B": B, "C": C}
    x = plots[2]
    top_col = max(plots, key=lambda p: col[p])
    top_pho = max(plots, key=lambda p: pho[p])

    add(AB, ["A", "B"], f"Plot {x} had {col[x]}% root colonization and a shoot phosphorus of {pho[x]:.2f} mg/g.", "SUPPORTED", "none")
    add(AB, ["A", "B"], f"Plot {x} had {col[x]}% root colonization and a shoot phosphorus of {pho[x] + 0.9:.2f} mg/g.", "CONTRADICTED",
        "one side of a join changed")
    add(AB, ["A", "B"], f"The plot with the highest root colonization, {top_col}, also had the highest shoot phosphorus.",
        "SUPPORTED" if top_col == top_pho else "CONTRADICTED", "none" if top_col == top_pho else "a pattern claimed across two tables that one plot breaks")
    t = 40
    high = [p for p in plots if col[p] > t]
    u = round(min(pho[p] for p in high) - 0.05, 2)
    add(AB, ["A", "B"], f"Every plot with root colonization above {t}% had a shoot phosphorus above {u:.2f} mg/g.", "SUPPORTED", "none")
    u2 = round(sorted(pho[p] for p in high)[0] + 0.05, 2)
    add(AB, ["A", "B"], f"Every plot with root colonization above {t}% had a shoot phosphorus above {u2:.2f} mg/g.", "CONTRADICTED",
        "all, across two tables, with a counterexample")
    listed_high = [p for p in plots[:4] if col[p] > t]
    u3 = round(min(pho[p] for p in listed_high) - 0.05, 2)
    add({"A": A, "B": Bpart}, ["B"], f"In all six plots, root colonization above {t}% went with a shoot phosphorus above {u3:.2f} mg/g.",
        "NOT_SUPPORTED", "all six, when the plant table lists four")
    mi = sum(col[p] for p in plots if inoc[p]) / 3
    mu = sum(col[p] for p in plots if not inoc[p]) / 3
    add({"A": A, "C": C}, ["A", "C"], f"The three inoculated plots had a higher mean root colonization ({mi:.1f}%) than the three uninoculated plots ({mu:.1f}%).",
        "SUPPORTED", "none")
    add({"A": A, "C": C}, ["A", "C"], f"The three uninoculated plots had a higher mean root colonization than the three inoculated plots.",
        "CONTRADICTED", "the two groups swapped")
    # the causal claim is made about a plot that does have the highest shoot phosphorus, so that its premise holds
    # and the only fault is the leap from association to cause. (In its first version the claim named the plot with
    # the highest colonization, which in two replicates has the lowest phosphorus: the claim was then contradicted
    # by the evidence, not merely unsupported, and the stored label was wrong. RECORD 2026-11-28-49.)
    assert pho[top_pho] > sorted(pho.values())[-2] and col[top_pho] > sum(col.values()) / 6
    add(AB, [], f"Root colonization by {fungus} caused the higher shoot phosphorus in plot {top_pho}.", "NOT_SUPPORTED",
        "an association stated as a cause")
    add(ABC, [], f"The fungus received carbon from {host} in the inoculated plots.", "NOT_SUPPORTED",
        "one side of the exchange measured, the other claimed")
    add(ABC, [], f"Soil phosphorus was the reason shoot phosphorus differed between plots.", "NOT_SUPPORTED",
        "a cause chosen among measured variables")

out = sys.argv[1] if len(sys.argv) > 1 else "claims_cross.jsonl"
with open(out, "w") as fh:
    for it in items:
        fh.write(json.dumps(it) + "\n")
from collections import Counter
print(len(items), "items ->", out)
print("by label:", dict(Counter(i["label"] for i in items)))
print("needing two outputs for the rationale:", sum(len(i["needs"]) >= 2 for i in items))
