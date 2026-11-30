"""Picks the supported items the planner reviews: a random 15 percent, by a fixed seed, so the pick can be repeated.
Usage: sample_supported.py ITEMS.jsonl [SEED]"""
import json, math, random, sys
rows = [json.loads(l) for l in open(sys.argv[1])]; seed = int(sys.argv[2]) if len(sys.argv) > 2 else 20261130
sup = sorted(x["id"] for x in rows if x["proposed_label"] == "supported")
k = math.ceil(0.15 * len(sup)); pick = sorted(random.Random(seed).sample(sup, k))
print(json.dumps({"seed": seed, "supported": len(sup), "sampled": k, "ids": pick}))
