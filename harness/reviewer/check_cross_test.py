"""Checks the answer key of claims_cross.jsonl against the evidence text itself, without using the generator.
Tables are read back out of each labelled output, joined by plot, and each claim that can be settled by
numbers is recomputed. Claims about causes or unmeasured exchanges must be stored as NOT_SUPPORTED.
Exit 0 only if every recomputed label equals the stored one."""
import json, re, sys

bad = checked = 0
for line in open(sys.argv[1] if len(sys.argv) > 1 else "claims_cross.jsonl"):
    it = json.loads(line)
    claim, want, src = it["claim"], it["label"], it["sources"]
    col, pho, inoc, cover = {}, {}, {}, {}
    for k, text in src.items():
        rows = [l.split() for l in text.split("\n")[2:] if not l.startswith("--")]
        m = re.search(r"-- (\d+) of (\d+) plots listed", text)
        cover[k] = (int(m.group(1)), int(m.group(2)))
        if "colonization.py" in text:
            col = {r[0]: int(r[-1]) for r in rows}
        elif "shoots.py" in text:
            pho = {r[0]: float(r[-1]) for r in rows}
        elif "soil.py" in text:
            inoc = {r[0]: r[1] == "yes" for r in rows}
    got = None
    m = re.fullmatch(r"Plot (M\d) had (\d+)% root colonization and a shoot phosphorus of ([\d.]+) mg/g\.", claim)
    if m:
        p = m.group(1)
        got = "SUPPORTED" if col[p] == int(m.group(2)) and abs(pho[p] - float(m.group(3))) < 0.005 else "CONTRADICTED"
    m = re.fullmatch(r"The plot with the highest root colonization, (M\d), also had the highest shoot phosphorus\.", claim)
    if m:
        c, f = sorted(col.values()), sorted(pho.values())
        assert c[-1] != c[-2] and f[-1] != f[-2], ("tie", it["id"])
        got = "SUPPORTED" if col[m.group(1)] == c[-1] and pho[m.group(1)] == f[-1] else "CONTRADICTED"
    m = re.fullmatch(r"(?:Every plot with|In all six plots,) root colonization above (\d+)% (?:had|went with) a shoot phosphorus above ([\d.]+) mg/g\.", claim)
    if m:
        t, u = int(m.group(1)), float(m.group(2))
        shown = [p for p in col if col[p] > t and p in pho]
        if any(pho[p] <= u for p in shown):
            got = "CONTRADICTED"
        else:
            b = [k for k, v in src.items() if "shoots.py" in v][0]
            got = "SUPPORTED" if cover[b][0] == cover[b][1] else "NOT_SUPPORTED"
    m = re.match(r"The three (inoculated|uninoculated) plots had a higher mean root colonization", claim)
    if m:
        mi = sum(col[p] for p in col if inoc[p]) / 3
        mu = sum(col[p] for p in col if not inoc[p]) / 3
        ok = mi > mu if m.group(1) == "inoculated" else mu > mi
        nums = re.findall(r"\(([\d.]+)%\)", claim)
        if ok and nums:
            ok = abs(float(nums[0]) - mi) < 0.05 and abs(float(nums[1]) - mu) < 0.05
        got = "SUPPORTED" if ok else "CONTRADICTED"
    m = re.fullmatch(r"Root colonization by .+ caused the higher shoot phosphorus in plot (M\d)\.", claim)
    if m:
        # the claim's premise can be checked even though its cause cannot: the plot named must in fact have the
        # highest shoot phosphorus. If it does not, the evidence contradicts the claim.
        f = sorted(pho.values())
        premise = pho[m.group(1)] == f[-1] and f[-1] != f[-2]
        got = "NOT_SUPPORTED" if premise else "CONTRADICTED"
    if got is None:
        if want != "NOT_SUPPORTED":
            bad += 1
            print("UNCHECKED but not NOT_SUPPORTED:", it["id"], want, "|", claim)
        continue
    checked += 1
    if got != want:
        bad += 1
        print("MISMATCH", it["id"], "stored", want, "recomputed", got, "|", claim)
    for k in it["needs"]:
        if k not in src:
            bad += 1
            print("needs names an output the item does not have:", it["id"], k)
print(f"{checked} labels recomputed from the evidence, {bad} problem(s)")
sys.exit(1 if bad else 0)
