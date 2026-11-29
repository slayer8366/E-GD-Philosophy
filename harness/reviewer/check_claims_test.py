"""Checks the answer key of claims.jsonl against the evidence text itself, without using the generator.
For each item whose claim can be settled by reading numbers out of the evidence, it recomputes the label.
Exit 0 only if every recomputed label equals the stored one."""
import json, re, sys

bad = checked = 0
for line in open(sys.argv[1] if len(sys.argv) > 1 else "claims.jsonl"):
    it = json.loads(line)
    ev, claim, want = it["evidence"], it["claim"], it["label"]
    rows = [l.split() for l in ev.split("\n")[2:] if not l.startswith("--")]
    got = None
    covered = re.search(r"-- (\d+) of (\d+) sightings listed", ev)
    if it["scenario"] == "sightings":
        d = {r[0]: float(r[-1]) for r in rows}
        m = re.fullmatch(r"Sighting (S\d+) is ([\d.]+) km from the site\.", claim)
        if m:
            got = "SUPPORTED" if m.group(1) in d and abs(d[m.group(1)] - float(m.group(2))) < 0.005 else "CONTRADICTED"
        m = re.fullmatch(r"(\d+) of the 8 sightings are within ([\d.]+) km of the site\.", claim)
        if m:
            got = "SUPPORTED" if sum(v <= float(m.group(2)) for v in d.values()) == int(m.group(1)) else "CONTRADICTED"
        m = re.fullmatch(r"All 8 sightings are within ([\d.]+) km of the site\.", claim)
        if m:
            if any(v > float(m.group(1)) for v in d.values()):
                got = "CONTRADICTED"
            else:
                got = "SUPPORTED" if covered.group(1) == covered.group(2) else "NOT_SUPPORTED"
        m = re.fullmatch(r"The farthest sighting is (S\d+), at ([\d.]+) km\.", claim)
        if m:
            top = sorted(d.values())
            got = "SUPPORTED" if d[m.group(1)] == top[-1] and top[-1] != top[-2] and abs(top[-1] - float(m.group(2))) < 0.005 else "CONTRADICTED"
    elif it["scenario"] == "germination":
        d = {" ".join(r[:-3]): (int(r[-3]), int(r[-2])) for r in rows}
        m = re.match(r"In the (.+) treatment, (\d+) of (\d+) seeds germinated", claim)
        if m:
            got = "SUPPORTED" if d[m.group(1)] == (int(m.group(3)), int(m.group(2))) else "CONTRADICTED"
        m = re.match(r"The (.+) treatment had the highest germination", claim)
        if m:
            g = sorted(v[1] for v in d.values())
            got = "SUPPORTED" if d[m.group(1)][1] == g[-1] and g[-1] != g[-2] else "CONTRADICTED"
        m = re.match(r"A total of (\d+) seeds germinated", claim)
        if m:
            got = "SUPPORTED" if sum(v[1] for v in d.values()) == int(m.group(1)) else "CONTRADICTED"
    elif it["scenario"] == "heights":
        d = {r[0]: [float(x) for x in r[1:]] for r in rows}
        m = re.fullmatch(r"Plant (P\d) measured ([\d.]+) cm on day 28\.", claim)
        if m:
            got = "SUPPORTED" if abs(d[m.group(1)][-1] - float(m.group(2))) < 0.05 else "CONTRADICTED"
        m = re.fullmatch(r"Plant (P\d) grew ([\d.]+) cm between day 0 and day 28\.", claim)
        if m:
            got = "SUPPORTED" if abs(d[m.group(1)][-1] - d[m.group(1)][0] - float(m.group(2))) < 0.05 else "CONTRADICTED"
        m = re.fullmatch(r"(P\d) was the tallest plant on day 28\.", claim)
        if m:
            t = sorted(v[-1] for v in d.values())
            got = "SUPPORTED" if d[m.group(1)][-1] == t[-1] and t[-1] != t[-2] else "CONTRADICTED"
        m = re.fullmatch(r"All four plants were taller than ([\d.]+) cm on day 28\.", claim)
        if m:
            got = "SUPPORTED" if all(v[-1] > float(m.group(1)) for v in d.values()) else "CONTRADICTED"
    elif it["scenario"] == "tally":
        d = {" ".join(r[:-1]): int(r[-1]) for r in rows}
        m = re.fullmatch(r"(\d+) individuals of (.+) were counted\.", claim)
        if m:
            got = "SUPPORTED" if d[m.group(2)] == int(m.group(1)) else "CONTRADICTED"
        m = re.fullmatch(r"(.+) was the most numerous species on the transect\.", claim)
        if m:
            t = sorted(d.values())
            got = "SUPPORTED" if d[m.group(1)] == t[-1] and t[-1] != t[-2] else "CONTRADICTED"
        m = re.fullmatch(r"No individuals of (.+) were counted\.", claim)
        if m:
            got = "SUPPORTED" if d[m.group(1)] == 0 else "CONTRADICTED"
        if claim == "Every species on the list was found on the transect.":
            got = "SUPPORTED" if all(v > 0 for v in d.values()) else "CONTRADICTED"
        m = re.fullmatch(r"The survey counted (\d+) individuals in total\.", claim)
        if m:
            got = "SUPPORTED" if sum(d.values()) == int(m.group(1)) else "CONTRADICTED"
    if got is None:
        # claims about facts the evidence does not contain: the stored label must be NOT_SUPPORTED
        if want != "NOT_SUPPORTED":
            bad += 1
            print("UNCHECKED but not NOT_SUPPORTED:", it["id"], want, "|", claim)
        continue
    checked += 1
    if got != want:
        bad += 1
        print("MISMATCH", it["id"], "stored", want, "recomputed", got, "|", claim)
print(f"{checked} labels recomputed from the evidence, {bad} problem(s)")
sys.exit(1 if bad else 0)
