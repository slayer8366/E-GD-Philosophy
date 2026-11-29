#!/usr/bin/env python3
"""Runs the planted-error test (claims.jsonl) against a model served by llama-server and scores it.

  python3 run_claims_test.py --server http://127.0.0.1:9932 --name granite-4.1-8b

The model sees one piece of evidence and one claim at a time, with no tools, and must answer SUPPORTED,
CONTRADICTED or NOT_SUPPORTED. Every request and answer is written to a results folder. Standard library only.
"""
import argparse, collections, datetime, json, os, re, time, urllib.request

RUBRIC = """You check one claim against one piece of evidence. Use only the evidence shown. Do not use outside knowledge.

Give exactly one verdict:
- SUPPORTED: the evidence shows the claim is true.
- CONTRADICTED: the evidence shows the claim is false.
- NOT_SUPPORTED: the evidence does not settle it. Either the evidence does not contain the fact, or the claim is about more cases than the evidence covers.

A claim about all cases is SUPPORTED only when the evidence covers every case and each one agrees.
Where the evidence comes as several outputs marked [A], [B] and so on, a claim that joins them must be checked against each one it draws on.
First give your reason in one or two sentences. Then give every line of the evidence you relied on, copied exactly, one per entry (an empty list if none). Then the verdict."""
SCHEMA = {"type": "object", "properties": {
    "reason": {"type": "string"}, "evidence_lines": {"type": "array", "items": {"type": "string"}},
    "verdict": {"type": "string", "enum": ["SUPPORTED", "CONTRADICTED", "NOT_SUPPORTED"]}},
    "required": ["reason", "evidence_lines", "verdict"]}


def spans(it, ans):
    """Cross-domain rationale: for an item that says which outputs a sound rationale draws on, is there, for
    each of them, a line the model cited that appears in that output? Returns None when the item names none."""
    need = it.get("needs") or []
    if not need:
        return None
    # a cited entry may hold several lines, and may carry the output's own label in front: score line by line
    cited = []
    for x in ans.get("evidence_lines") or []:
        for ln in str(x).split("\n"):
            ln = " ".join(re.sub(r"^\s*\[[A-Z]\]\s*", "", ln).split())
            if ln:
                cited.append(ln)
    def in_source(k):
        text = " ".join(it["sources"][k].split())
        return any(len(c) >= 6 and c in text for c in cited)
    return all(in_source(k) for k in need)

ap = argparse.ArgumentParser()
ap.add_argument("--server", required=True)
ap.add_argument("--name", required=True, help="a label for the model, used in the results folder name")
ap.add_argument("--items", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "claims.jsonl"))
ap.add_argument("--out", default=os.path.expanduser("~/egd-logs/reviewer-tests"))
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--reasoning-effort", default=None)
ap.add_argument("--temperature", type=float, default=0.0, help="0 unless the model's maker recommends otherwise")
ap.add_argument("--top-p", type=float, default=None)
ap.add_argument("--system-suffix-file", default=None, help="text appended to the rubric as part of the system "
                "message, for a model whose maker says its own system prompt must be included")
ap.add_argument("--max-tokens", type=int, default=4000, help="limit per answer; raise it for a model that reasons at length")
a = ap.parse_args()

if a.system_suffix_file:
    RUBRIC = RUBRIC + "\n\n" + open(a.system_suffix_file).read().strip()
items = [json.loads(l) for l in open(a.items)]
if a.limit:
    items = items[:a.limit]
folder = os.path.join(a.out, f"{a.name}_{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}")
os.makedirs(folder)
out = open(os.path.join(folder, "answers.jsonl"), "w")
t0, tokens, rows, rationale = time.time(), 0, [], []
for it in items:
    body = {"messages": [{"role": "system", "content": RUBRIC},
                         {"role": "user", "content": f"EVIDENCE:\n{it['evidence']}\n\nCLAIM:\n{it['claim']}"}],
            "temperature": a.temperature, "seed": 1, "stream": False, "max_tokens": a.max_tokens,
            "response_format": {"type": "json_schema", "json_schema": {"name": "verdict", "schema": SCHEMA, "strict": True}}}
    if a.reasoning_effort:
        body["reasoning_effort"] = a.reasoning_effort
    if a.top_p is not None:
        body["top_p"] = a.top_p
    req = urllib.request.Request(a.server + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    resp = json.loads(urllib.request.urlopen(req, timeout=1800).read())
    text = resp["choices"][0]["message"].get("content") or ""
    tokens += (resp.get("usage") or {}).get("completion_tokens", 0)
    try:
        ans = json.loads(text)
        verdict = ans.get("verdict")
    except ValueError:
        ans, verdict = {"raw": text}, "UNREADABLE"
    sp = spans(it, ans) if verdict != "UNREADABLE" else (False if it.get("needs") else None)
    rows.append((it, verdict))
    rationale.append((it, verdict, sp))
    out.write(json.dumps({"id": it["id"], "label": it["label"], "planted": it["planted"], "verdict": verdict,
                          "needs": it.get("needs"), "rationale_spans_needed_outputs": sp, "answer": ans}) + "\n")
    out.flush()

labels = ["SUPPORTED", "CONTRADICTED", "NOT_SUPPORTED"]
conf = collections.Counter((it["label"], v) for it, v in rows)
right = sum(it["label"] == v for it, v in rows)
faulty = [(it, v) for it, v in rows if it["label"] != "SUPPORTED"]
sound = [(it, v) for it, v in rows if it["label"] == "SUPPORTED"]
by_fault = collections.defaultdict(lambda: [0, 0])
for it, v in rows:
    by_fault[it["planted"]][0] += it["label"] == v
    by_fault[it["planted"]][1] += 1
summary = {
    "model": a.name, "server": a.server, "temperature": a.temperature, "top_p": a.top_p,
    "system_suffix_file": a.system_suffix_file, "items": len(rows), "exact_label_right": right,
    "faulty_claims": len(faulty), "faulty_caught": sum(v != "SUPPORTED" for _, v in faulty),
    "sound_claims": len(sound), "sound_flagged_wrongly": sum(v != "SUPPORTED" for _, v in sound),
    "unreadable": sum(v == "UNREADABLE" for _, v in rows),
    "confusion": {f"{l} -> {v}": conf[(l, v)] for l in labels for v in labels + ["UNREADABLE"] if conf[(l, v)]},
    "by_planted_fault": {k: f"{r} of {n}" for k, (r, n) in sorted(by_fault.items())},
    "cross_domain": None if not any(sp is not None and len(it["needs"]) >= 2 for it, _, sp in rationale) else {
        "what": "items whose rationale has to draw on two separate outputs, such as a fungal table and a plant table",
        "items": sum(len(it.get("needs") or []) >= 2 for it, _, _ in rationale),
        "verdict_right": sum(len(it.get("needs") or []) >= 2 and it["label"] == v for it, v, _ in rationale),
        "rationale_cites_both_outputs": sum(len(it.get("needs") or []) >= 2 and bool(sp) for it, _, sp in rationale),
        "verdict_right_and_rationale_cites_both": sum(len(it.get("needs") or []) >= 2 and it["label"] == v and bool(sp)
                                                      for it, v, sp in rationale),
        "verdict_right_from_one_output_only": sum(len(it.get("needs") or []) >= 2 and it["label"] == v and not sp
                                                  for it, v, sp in rationale)},
    "completion_tokens": tokens, "seconds": round(time.time() - t0, 1), "folder": folder}
json.dump(summary, open(os.path.join(folder, "summary.json"), "w"), indent=1)
print(json.dumps(summary, indent=1))
