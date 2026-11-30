#!/usr/bin/env python3
"""Runs the real-error reviewer test against a model served by llama-server.

  python3 run_real_items.py --server http://127.0.0.1:9932 --name gemma-4-12b --items SUBSET.jsonl --out PRIVATE_FOLDER

Same rubric and answer form as run_claims_test.py (read from that file, not copied). Each request holds the rubric,
then the whole evidence of one run, then one claim, so consecutive items of a run share their prefix and the
server's prompt cache reuses it. Items are sent grouped by run. It sets no label and scores nothing: it writes
each verdict beside the item's proposed label, with the server's timings. The items and the answers quote task
content, so --out must be a private folder. Standard library only.
"""
import argparse, ast, datetime, json, os, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
def from_runner(name):
    tree = ast.parse(open(os.path.join(HERE, "run_claims_test.py")).read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == name:
            return ast.literal_eval(node.value)
RUBRIC, SCHEMA = from_runner("RUBRIC"), from_runner("SCHEMA")
WORD = {"supported": "SUPPORTED", "contradicted": "CONTRADICTED", "not supported": "NOT_SUPPORTED"}

ap = argparse.ArgumentParser()
ap.add_argument("--server", required=True); ap.add_argument("--name", required=True)
ap.add_argument("--items", required=True); ap.add_argument("--out", required=True)
ap.add_argument("--only", default=None, help="a JSON file holding a list of item ids to send; the rest are skipped")
ap.add_argument("--reasoning-effort", default=None)
ap.add_argument("--temperature", type=float, default=0.0)
ap.add_argument("--max-tokens", type=int, default=8000)
a = ap.parse_args()

items = [json.loads(l) for l in open(a.items)]
if a.only:
    keep = set(json.load(open(a.only))); items = [x for x in items if x["id"] in keep]
items.sort(key=lambda x: (x["run"], x["n"]))
base = os.path.dirname(os.path.dirname(os.path.abspath(a.items)))
folder = os.path.join(a.out, f"{a.name}_{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}")
os.makedirs(folder, mode=0o700)
out = open(os.path.join(folder, "answers.jsonl"), "w")
t0 = time.time(); evidence = {}
for it in items:
    if it["run"] not in evidence:
        evidence = {it["run"]: open(os.path.join(base, it["evidence_path"])).read()}
    claim = (it["heading"] + ": " if it.get("heading") else "") + it["sentence"]
    body = {"messages": [{"role": "system", "content": RUBRIC},
                         {"role": "user", "content": f"EVIDENCE:\n{evidence[it['run']]}\n\nCLAIM:\n{claim}"}],
            "temperature": a.temperature, "seed": 1, "stream": False, "max_tokens": a.max_tokens, "cache_prompt": True,
            "response_format": {"type": "json_schema", "json_schema": {"name": "verdict", "schema": SCHEMA, "strict": True}}}
    if a.reasoning_effort:
        body["reasoning_effort"] = a.reasoning_effort
    req = urllib.request.Request(a.server + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t1 = time.time()
    try:
        resp = json.loads(urllib.request.urlopen(req, timeout=3600).read())
        text = resp["choices"][0]["message"].get("content") or ""
        try:
            ans = json.loads(text); verdict = ans.get("verdict") or "BLANK"
        except ValueError:
            ans, verdict = {"raw": text}, ("BLANK" if not text.strip() else "UNREADABLE")
        tm, usage = resp.get("timings") or {}, resp.get("usage") or {}
    except Exception as e:
        ans, verdict, tm, usage = {"error": str(e)[:300]}, "ERROR", {}, {}
    out.write(json.dumps({"id": it["id"], "run": it["run"], "item_class": it.get("item_class"),
                          "label": WORD[it["proposed_label"]], "verdict": verdict, "seconds": round(time.time() - t1, 2),
                          "prompt_n": tm.get("prompt_n"), "cache_n": tm.get("cache_n"), "prompt_ms": tm.get("prompt_ms"),
                          "predicted_n": tm.get("predicted_n"), "predicted_ms": tm.get("predicted_ms"),
                          "prompt_tokens": usage.get("prompt_tokens"), "answer": ans}) + "\n")
    out.flush()
json.dump({"model": a.name, "server": a.server, "temperature": a.temperature, "reasoning_effort": a.reasoning_effort,
           "items_file": a.items, "only": a.only, "items": len(items), "seconds": round(time.time() - t0, 1),
           "folder": folder}, open(os.path.join(folder, "run.json"), "w"), indent=1)
print(folder)
