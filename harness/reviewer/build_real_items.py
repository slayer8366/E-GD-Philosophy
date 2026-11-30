"""Builds reviewer-test items from the model's own logged runs (planner's Task 04, Part 1).
For each run: the evidence is the task prompt, labelled E0, since the model sees it before it writes anything, then
every tool call and its output, in order, labelled E1, E2, ..., with the assistant's visible text between calls and
without its reasoning; the claims are the sentences of the final answer.
It writes evidence and unlabelled items. Labels are proposed by a reader and approved by the planner: this script
sets none. The output quotes tasks and answers, so it is answer-key material and is written outside the repository.
Usage: build_real_items.py OUT_DIR RUN_FOLDER [RUN_FOLDER ...]"""
import importlib.util, json, os, sys
harness_py = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "egd_harness.py")
spec = importlib.util.spec_from_file_location("h", harness_py); h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
out = sys.argv[1]; os.makedirs(out, exist_ok=True); items = []
for folder in sys.argv[2:]:
    run = os.path.basename(folder.rstrip("/")); ev = [json.loads(l) for l in open(os.path.join(folder, "events.jsonl"))]
    comps = [e for e in ev if e.get("kind") == "completion"]; n = 0
    lines = ["[E0] the task prompt\n" + open(os.path.join(folder, "prompt.txt")).read().rstrip() + "\n"]
    for c in comps[:-1]:
        m = c["response"]["choices"][0]["message"]
        if (m.get("content") or "").strip(): lines.append(f"[assistant, turn {c['turn']}]\n{m['content'].strip()}\n")
        for e in ev:
            if e.get("kind") == "tool" and e.get("turn") == c["turn"]:
                n += 1; r = e.get("result")
                txt = r.get("plain_text_response") if isinstance(r, dict) and isinstance(r.get("plain_text_response"), str) else json.dumps(r)
                lines.append(f"[E{n}] {e['name']} {json.dumps(e.get('params'))}\n{txt}\n")
    final = comps[-1]["response"]["choices"][0]["message"].get("content") or ""
    open(os.path.join(out, run + ".evidence.txt"), "w").write("\n".join(lines)); open(os.path.join(out, run + ".final.txt"), "w").write(final)
    for i, s in enumerate(h.report_units(final), 1): items.append({"id": f"{run}#{i:02d}", "run": run, "n": i, "evidence_file": run + ".evidence.txt", "evidence_labels": n, "sentence": s})
    print(run, "evidence entries", n, "sentences", sum(1 for x in items if x["run"] == run))
with open(os.path.join(out, "items-unlabelled.jsonl"), "w") as f:
    for x in items: f.write(json.dumps(x) + "\n")
print("items", len(items), "written to", out)
