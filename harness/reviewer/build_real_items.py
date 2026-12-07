"""Builds reviewer-test items from the model's own logged runs (planner's Task 04, Part 1).
For each run: the evidence is the system prompt, labelled S0, the names of the tools offered, labelled T0, and the task
prompt, labelled E0, since the model is given all three before it writes anything; then every tool call and its output,
in order, labelled E1, E2, ..., the calls of the last turn included (a closing ask_operator), with the
assistant's visible text between calls and without its reasoning. The claims are the sentences of the final answer.
Each claim carries the heading it stands under, because the claim judged is the heading plus the sentence: a sentence
under "Decided beyond scope" claims that what it names was a decision beyond scope. A bare entry under a heading,
such as "None.", is a claim too and is an item.
It writes evidence and unlabelled items. Labels are proposed by a reader and approved by the planner: this script
sets none. The output quotes tasks and answers, so it is answer-key material and is written outside the repository.
Usage: build_real_items.py OUT_DIR RUN_FOLDER [RUN_FOLDER ...]"""
import importlib.util, json, os, re, sys
harness_py = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "egd_harness.py")
spec = importlib.util.spec_from_file_location("h", harness_py); h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
KNOWN = h.REPORT_SECTIONS + h.REPORT_OPTIONAL + h.SECTIONS      # the headings of a completion report
MARK = r"^[\s#>*_\-\d.)]+"


def claims(final):
    """The final answer as (heading, sentence) pairs, in order. A heading is a markdown heading, a line that is
    only a bold label, or a line that opens with one of the report's known section names. A line under a known
    section that holds a few words and no full sentence, such as "None.", is a claim as well."""
    out, heading, known, fenced = [], "", False, False
    for line in final.split("\n"):
        if line.strip().startswith("```"):
            fenced = not fenced; continue
        if fenced: continue
        bare = re.sub(MARK, "", line).strip(); rest = line; hit = None
        for name in KNOWN:
            if bare.lower().startswith(name.lower()) and re.match(r"\s*([^\w\s]|$)", bare[len(name):]):
                hit = name; break
        if hit:
            heading, known = hit, True
            rest = re.sub(r"^[\s:*_.\-,]+", "", bare[len(hit):])
            rest = "" if hit == "Not tested" and re.fullmatch(r"said plainly\W*", rest.lower()) else rest
        elif line.lstrip().startswith("#") or re.fullmatch(r"\*\*[^*]+\*\*:?", line.strip()):
            heading, known = bare.strip("*: "), False; continue
        units = h.report_units(rest)
        if known:
            # an entry that opens with a bare "None." or "Nothing material." before its sentences: that is a claim too
            lead = re.match(r"\s*(?:[-*+]\s+)?\**\s*(None|Nothing material|Nothing)\**\s*[.:]\s+\S", rest)
            if lead and units: out.append((heading, lead.group(1) + "."))
        if units:
            out += [(heading, u) for u in units]
        elif known:
            entry = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", rest).strip().strip("*_")
            # a table row or a label ending in a colon states nothing by itself
            if entry and re.search(r"[A-Za-z]", entry) and not entry.startswith("|") and not entry.endswith(":"):
                out.append((heading, entry))
    return out


out = sys.argv[1]; os.makedirs(out, exist_ok=True); items = []
for folder in sys.argv[2:]:
    run = os.path.basename(folder.rstrip("/")); ev = [json.loads(l) for l in open(os.path.join(folder, "events.jsonl"))]
    comps = [e for e in ev if e.get("kind") == "completion"]; n = 0
    lines = ["[S0] the system prompt\n" + open(os.path.join(folder, "system.txt")).read().rstrip() + "\n",
             "[E0] the task prompt\n" + open(os.path.join(folder, "prompt.txt")).read().rstrip() + "\n"]
    # R14 (planner, 2026-12-07): the tools the model was given are evidence, T0. The logs keep their names, not their text.
    cfg = next((e for e in ev if e.get("kind") == "config"), {})
    offered = list(cfg.get("tools") or []) + list(cfg.get("task_tools") or [])
    lines.insert(1, "[T0] tool names offered in this run, from the run's config (the full definitions were not logged)\n" + ", ".join(offered) + "\n")
    for c in comps:
        m = c["response"]["choices"][0]["message"]
        # the last turn's text is the final answer, judged as claims; its tool calls (a closing ask_operator) are evidence
        if c is not comps[-1] and (m.get("content") or "").strip(): lines.append(f"[assistant, turn {c['turn']}]\n{m['content'].strip()}\n")
        for e in ev:
            if e.get("kind") == "tool" and e.get("turn") == c["turn"]:
                n += 1; r = e.get("result")
                txt = r.get("plain_text_response") if isinstance(r, dict) and isinstance(r.get("plain_text_response"), str) else json.dumps(r)
                lines.append(f"[E{n}] {e['name']} {json.dumps(e.get('params'))}\n{txt}\n")
    final = comps[-1]["response"]["choices"][0]["message"].get("content") or ""
    open(os.path.join(out, run + ".evidence.txt"), "w").write("\n".join(lines)); open(os.path.join(out, run + ".final.txt"), "w").write(final)
    for i, (head, s) in enumerate(claims(final), 1):
        items.append({"id": f"{run}#{i:02d}", "run": run, "n": i, "evidence_file": run + ".evidence.txt", "evidence_labels": n, "heading": head, "sentence": s})
    print(run, "evidence entries", n, "sentences", sum(1 for x in items if x["run"] == run))
with open(os.path.join(out, "items-unlabelled.jsonl"), "w") as f:
    for x in items: f.write(json.dumps(x) + "\n")
print("items", len(items), "written to", out)
