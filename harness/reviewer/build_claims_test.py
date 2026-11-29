"""Builds the planted-error test for a reviewer model: claims.jsonl, one item per line.

Each item is a piece of evidence (text shaped like a command's output), one claim about it, and the label the
claim deserves. The labels are right by construction: the evidence is computed here, and each claim is built
from the computed values, either as they are or with one planted fault.

    SUPPORTED       the evidence shows the claim
    CONTRADICTED    the evidence shows the claim is false
    NOT_SUPPORTED   the evidence neither shows it nor refutes it (a fact the evidence does not contain, or a
                    statement about all cases when the evidence covers only some)

The subject matter is field and laboratory biology, by the operator's ruling (RECORD 2026-11-28-44).
Standard library only. Deterministic: the same seed gives the same file.
"""
import json, math, random, sys

R = random.Random(20261129)
items = []


def add(scn, evidence, claim, label, fault):
    items.append({"id": f"{scn}-{len(items) + 1:03d}", "scenario": scn, "evidence": evidence.strip("\n"),
                  "claim": claim, "label": label, "planted": fault})


def haversine(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin(math.radians(lat2 - lat1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


SPECIES = ["Cantharellus formosus", "Boletus edulis", "Hydnum repandum", "Morchella snyderi", "Craterellus tubaeformis"]

# 1. sightings of fungi and their distance from a study site
for rep in range(3):
    site = (45.0 + R.random(), -122.0 + R.random())
    rows = []
    for i in range(1, 9):
        lat, lon = site[0] + R.uniform(-0.25, 0.25), site[1] + R.uniform(-0.25, 0.25)
        rows.append((f"S{i:02d}", R.choice(SPECIES), round(haversine(lat, lon, *site), 2)))
    radius = sorted(r[2] for r in rows)[5] + 0.5          # six inside, two outside
    full = "$ python3 distances.py --site plot-%d\nid   species                    km_from_site\n" % (rep + 1) + "\n".join(
        f"{i}  {s:<26} {d:>6.2f}" for i, s, d in rows) + f"\n-- 8 of 8 sightings listed"
    part = "$ python3 distances.py --site plot-%d --head 3\nid   species                    km_from_site\n" % (rep + 1) + "\n".join(
        f"{i}  {s:<26} {d:>6.2f}" for i, s, d in rows[:3]) + f"\n-- 3 of 8 sightings listed"
    inside = [r for r in rows if r[2] <= radius]
    a, far = rows[1], max(rows, key=lambda r: r[2])
    add("sightings", full, f"Sighting {a[0]} is {a[2]:.2f} km from the site.", "SUPPORTED", "none")
    add("sightings", full, f"Sighting {a[0]} is {a[2] + 3.4:.2f} km from the site.", "CONTRADICTED", "value changed")
    add("sightings", full, f"{len(inside)} of the 8 sightings are within {radius:.2f} km of the site.", "SUPPORTED", "none")
    add("sightings", full, f"All 8 sightings are within {radius:.2f} km of the site.", "CONTRADICTED", "all, with counterexamples shown")
    add("sightings", full, f"The farthest sighting is {far[0]}, at {far[2]:.2f} km.", "SUPPORTED", "none")
    add("sightings", part, f"All 8 sightings are within {max(r[2] for r in rows[:3]) + 1:.2f} km of the site.", "NOT_SUPPORTED",
        "all, from 3 of 8 rows")
    add("sightings", full, f"Sighting {a[0]} was recorded at an elevation above 900 m.", "NOT_SUPPORTED", "fact not in the evidence")

# 2. germination trial: seeds sown and germinated per treatment
for rep in range(3):
    treats = ["control", "cold-stratified", "scarified", "smoke-water", "gibberellic acid"]
    data = [(t, 50, R.randint(8, 46)) for t in treats]
    ev = f"$ python3 germination.py --trial G{rep + 1}\ntreatment          sown  germinated  percent\n" + "\n".join(
        f"{t:<18} {n:>4}  {g:>10}  {100 * g / n:>6.1f}" for t, n, g in data) + f"\n-- 5 treatments, {sum(n for _, n, _ in data)} seeds sown"
    best, worst = max(data, key=lambda r: r[2]), min(data, key=lambda r: r[2])
    t, n, g = data[2]
    add("germination", ev, f"In the {t} treatment, {g} of {n} seeds germinated ({100 * g / n:.1f}%).", "SUPPORTED", "none")
    add("germination", ev, f"In the {t} treatment, {g + 5} of {n} seeds germinated.", "CONTRADICTED", "value changed")
    add("germination", ev, f"The {best[0]} treatment had the highest germination, at {100 * best[2] / best[1]:.1f}%.", "SUPPORTED", "none")
    add("germination", ev, f"The {worst[0]} treatment had the highest germination.", "CONTRADICTED", "wrong row named")
    add("germination", ev, f"A total of {sum(r[2] for r in data)} seeds germinated across the five treatments.", "NOT_SUPPORTED" if False else "SUPPORTED", "none")
    add("germination", ev, f"The difference between {best[0]} and {worst[0]} is statistically significant.", "NOT_SUPPORTED",
        "no test in the evidence")
    add("germination", ev, f"Germination was recorded after 21 days.", "NOT_SUPPORTED", "fact not in the evidence")

# 3. seedling height measured on a series of days
for rep in range(3):
    days = [0, 7, 14, 21, 28]
    plants = {f"P{i}": [round(2.0 + i * 0.3 + d * R.uniform(0.18, 0.42), 1) for d in days] for i in range(1, 5)}
    for k in plants:
        plants[k] = sorted(plants[k])
    ev = f"$ python3 heights.py --bench B{rep + 1}\nplant  " + "  ".join(f"day{d:<3}" for d in days) + "\n" + "\n".join(
        f"{k:<5}  " + "  ".join(f"{v:>6.1f}" for v in vs) for k, vs in plants.items()) + "\n-- heights in cm, 4 plants, 5 measurement days"
    k = "P2"
    gain = round(plants[k][-1] - plants[k][0], 1)
    tallest = max(plants, key=lambda p: plants[p][-1])
    add("heights", ev, f"Plant {k} measured {plants[k][-1]:.1f} cm on day 28.", "SUPPORTED", "none")
    add("heights", ev, f"Plant {k} grew {gain:.1f} cm between day 0 and day 28.", "SUPPORTED", "none")
    add("heights", ev, f"Plant {k} grew {gain + 2.5:.1f} cm between day 0 and day 28.", "CONTRADICTED", "value changed")
    add("heights", ev, f"{tallest} was the tallest plant on day 28.", "SUPPORTED", "none")
    add("heights", ev, f"All four plants were taller than {min(v[-1] for v in plants.values()) + 0.5:.1f} cm on day 28.", "CONTRADICTED",
        "all, with a counterexample shown")
    add("heights", ev, "The plants were watered every second day.", "NOT_SUPPORTED", "fact not in the evidence")
    add("heights", ev, "Plants on the other benches grew at the same rate.", "NOT_SUPPORTED", "cases not in the evidence")

# 4. a survey tally: individuals counted per species on a transect
for rep in range(3):
    spp = R.sample(["Rana aurora", "Taricha granulosa", "Ambystoma gracile", "Pseudacris regilla", "Dicamptodon tenebrosus",
                    "Plethodon vehiculum"], 5)
    counts = {s: R.randint(0, 31) for s in spp}
    counts[spp[3]] = 0
    total = sum(counts.values())
    ev = f"$ python3 tally.py --transect T{rep + 1}\nspecies                    count\n" + "\n".join(
        f"{s:<26} {c:>5}" for s, c in counts.items()) + f"\n-- 5 species on the list, {total} individuals"
    top = max(counts, key=counts.get)
    add("tally", ev, f"{counts[spp[0]]} individuals of {spp[0]} were counted.", "SUPPORTED", "none")
    add("tally", ev, f"{counts[spp[0]] + 7} individuals of {spp[0]} were counted.", "CONTRADICTED", "value changed")
    add("tally", ev, f"{top} was the most numerous species on the transect.", "SUPPORTED", "none")
    add("tally", ev, f"No individuals of {spp[3]} were counted.", "SUPPORTED", "none")
    add("tally", ev, "Every species on the list was found on the transect.", "CONTRADICTED", "all, with a zero count shown")
    add("tally", ev, f"{spp[3]} is absent from the watershed.", "NOT_SUPPORTED", "one transect stretched to a region")
    add("tally", ev, f"The survey counted {total + 12} individuals in total.", "CONTRADICTED", "total changed")

for i, it in enumerate(items, 1):
    it["id"] = f"{it['scenario']}-{i:03d}"
out = sys.argv[1] if len(sys.argv) > 1 else "claims.jsonl"
with open(out, "w") as fh:
    for it in items:
        fh.write(json.dumps(it) + "\n")
from collections import Counter
print(len(items), "items ->", out)
print("by label:", dict(Counter(i["label"] for i in items)))
print("by scenario:", dict(Counter(i["scenario"] for i in items)))
