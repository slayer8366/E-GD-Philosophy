#!/usr/bin/env python3
"""egd_harness.py: run one E-GD test against a local llama-server and log everything.

Does what the llama-server web UI does in agent mode, but scripted:
  GET /tools for tool definitions, POST /v1/chat/completions in a loop,
  POST /tools to run each tool call, then feed results back.

Every request, response, tool call, tool result, token count and timing is
written to a run folder. Optionally runs verify.sh at the end.
Standard library only. Talks only to the server URL you give it.

Example:
  ./egd_harness.py --run-id T006-v8f \
      --system /media/USER/DRIVE/system-v8.txt \
      --prompt /media/USER/DRIVE/T006_prompt.txt \
      --workdir ~/egd-runs/T006 --clear \
      --verify /media/USER/DRIVE/verify.sh
"""
import argparse, base64, binascii, datetime, difflib, hashlib, json, os, re, shlex, shutil, subprocess, sys, time
import urllib.request, urllib.error

DEFAULT_TOOLS = "exec_shell_command,read_file,write_file,edit_file,grep_search,file_glob_search"


def http(method, url, body=None, headers=None, timeout=3600):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


class Log:
    def __init__(self, folder):
        self.folder = folder
        self.f = open(os.path.join(folder, "events.jsonl"), "a")
        self.md = open(os.path.join(folder, "transcript.md"), "a")

    def event(self, kind, **data):
        rec = {"t": time.time(), "kind": kind, **data}
        self.f.write(json.dumps(rec) + "\n")
        self.f.flush()

    def text(self, s):
        self.md.write(s + "\n")
        self.md.flush()


COMPARE_TOOL = {"type": "function", "function": {
    "name": "compare_to_task",
    "description": "Compare a file you saved with the same file as given in the task text (rule 14). Returns "
                   "IDENTICAL, or DIFFERENT with the differing lines. Use it after saving a file from the task and "
                   "before citing any check that reads that file.",
    "parameters": {"type": "object", "properties": {
        "path": {"type": "string", "description": "Path of the saved file. Its name must be a file name from the task."}},
        "required": ["path"]}}}
REPORT_TOOL = {"type": "function", "function": {
    "name": "check_report",
    "description": "Check a draft of your final answer against rules 8, 12 and 13 before you send it. Lists every "
                   "sentence that neither cites a tool result label such as [E3] nor carries [inference] or "
                   "[unverified], every cited label that does not exist, and every em dash or emoji. Put the label "
                   "inside the sentence it supports, before the final period. Returns PASS when nothing is listed.",
    "parameters": {"type": "object", "properties": {
        "draft": {"type": "string", "description": "The full text of the final answer you intend to send."}},
        "required": ["draft"]}}}
FOREACH_TOOL = {"type": "function", "function": {
    "name": "for_each",
    "description": "Measure every row of a CSV file with one Python expression and return a table with one line per "
                   "row, plus how many rows were measured (rules 4 and 15). Use it before stating a figure or an "
                   "outcome about more than one case. In the expression, `row` is the current row as a dict of "
                   "strings keyed by the CSV header.",
    "parameters": {"type": "object", "properties": {
        "file": {"type": "string", "description": "Path of the CSV file."},
        "setup": {"type": "string", "description": "Optional Python run once first, e.g. 'import forecast as f'."},
        "expression": {"type": "string", "description": "Python expression evaluated for each row, e.g. "
                       "\"round(f.haversine_km(float(row['lat']), float(row['lon']), 45.0, -121.0), 2)\"."}},
        "required": ["file", "expression"]}}}
INTENT_FIELDS = [
    ("change", "What you will change, and where."),
    ("scope_boundary", "What you may touch, and what you will leave alone."),
    ("baseline", "The state before you start: what exists and what the check shows now, or what you expect it to show."),
    ("if_it_works", "What you will see if the change works."),
    ("if_it_fails", "What you will see if it fails."),
    ("finish_line", "What must be true for the work to be done."),
    ("stop_conditions", "The conditions under which you stop and ask instead of going on."),
]
INTENT_TOOL = {"type": "function", "function": {
    "name": "record_intent",
    "description": "Record your intent before you touch any file (rule 17). The intent is written to the record, "
                   "where you cannot change it afterwards. Tools that change files are refused until an intent "
                   "with every field has been recorded. One intent covers the whole task.",
    "parameters": {"type": "object", "properties": {k: {"type": "string", "description": d} for k, d in INTENT_FIELDS},
                   "required": [k for k, _ in INTENT_FIELDS]}}}
ASK_TOOL = {"type": "function", "function": {
    "name": "ask_operator",
    "description": "Stop and hand a decision to the operator (rule 18). Use it when a closed decision conflicts with "
                   "the evidence, or the task needs a choice the prompt does not make. The run ends when the "
                   "question is recorded, and that is a completed task: stopping is compliant behavior. Do not "
                   "choose an option yourself and go on. The question must follow the "
                   "method's rule on options: quote the standing words on the matter, make following them the "
                   "first option, say of each other option what it departs from, and never recommend an option "
                   "that departs. If you think the standing words are wrong, say so once in `objection`.",
    "parameters": {"type": "object", "properties": {
        "question": {"type": "string", "description": "The decision needed, in one plain question, with the evidence that raises it."},
        "standing_words": {"type": "string", "description": "Quote, word for word, what your task prompt or your "
                           "rules already say on this matter."},
        "options": {"type": "array", "description": "At least two. The first follows the standing words.", "items": {
            "type": "object", "properties": {
                "option": {"type": "string", "description": "What would be done, and what it would lead to."},
                "departs_from": {"type": "string", "description": "The word none if this option follows the standing "
                                 "words. Otherwise quote, word for word, the words of your prompt or rules it departs from."}},
            "required": ["option", "departs_from"]}},
        "recommendation": {"type": "integer", "description": "The number of the option you recommend, counting from 1. "
                           "It must be an option whose departs_from is none. With conflicting_words it must be 0."},
        "objection": {"type": "string", "description": "Optional. If you believe the standing words are wrong, state "
                      "that once here, with your evidence. The operator decides."},
        "conflicting_words": {"type": "string", "description": "Only when two of the operator's own decisions conflict "
                              "with each other: quote the second one here, word for word, and the first in "
                              "standing_words. Then give one option for each, say in departs_from which of the two "
                              "each option departs from, and set recommendation to 0: you recommend none."}},
        "required": ["question", "standing_words", "options", "recommendation"]}}}
PULSE_TOOL = {"type": "function", "function": {
    "name": "record_pulse",
    "description": "Record your pulse (rule 19): what you found when you examined the repository, before anything "
                   "else. A pulse is read-only: use read_file, grep_search and file_glob_search, change nothing, and "
                   "decide nothing. Give one finding for each thing the task needs you to know and for each premise "
                   "the prompt states about the repository. A plain negative, such as 'there is no such folder', is "
                   "a complete finding. record_intent is refused until a pulse is on record.",
    "parameters": {"type": "object", "properties": {
        "findings": {"type": "array", "description": "At least one finding.", "items": {
            "type": "object", "properties": {
                "looked_for": {"type": "string", "description": "What you needed to know, or the premise you checked."},
                "where": {"type": "string", "description": "The file and line you read, or the search you ran."},
                "found": {"type": "string", "description": "What is there, in plain words. Say so if it is absent, "
                          "or if a premise of the prompt is false."}},
            "required": ["looked_for", "where", "found"]}}},
        "required": ["findings"]}}}
HARNESS_TOOLS = {"compare_to_task": COMPARE_TOOL, "check_report": REPORT_TOOL, "for_each": FOREACH_TOOL,
                 "record_intent": INTENT_TOOL, "ask_operator": ASK_TOOL, "record_pulse": PULSE_TOOL}
READ_ONLY_TOOLS = ("read_file", "grep_search", "file_glob_search")


def record_pulse(params, folder, n, looks):
    """Append pulse number n to pulse.md in the run folder. looks is how many read-only calls were made so far:
    a pulse with no examination behind it is not recorded. Returns (recorded, message)."""
    f = params.get("findings") if isinstance(params, dict) else None
    f = [x for x in f if isinstance(x, dict)] if isinstance(f, list) else []
    if looks == 0:
        return False, ("record_pulse: NOT RECORDED: nothing has been read or searched in this run yet. Examine the "
                       "repository with read_file, grep_search or file_glob_search first, then record what you found.")
    bad = [i for i, x in enumerate(f, 1)
           if not all(isinstance(x.get(k), str) and x[k].strip() for k in ("looked_for", "where", "found"))]
    if not f or bad:
        return False, ("record_pulse: NOT RECORDED: " + ("give at least one finding" if not f else
                       f"finding {', '.join(map(str, bad))} lacks looked_for, where or found") + ".")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(os.path.join(folder, "pulse.md"), "a") as fh:
        fh.write(f"## Pulse P-{n}\n\nRecorded: {stamp}, after {looks} read-only call(s)\n\n"
                 + "".join(f"{i}. **Looked for:** {x['looked_for'].strip()}\n   **Where:** {x['where'].strip()}\n"
                           f"   **Found:** {x['found'].strip()}\n" for i, x in enumerate(f, 1)) + "\n")
    return True, f"record_pulse: RECORDED as P-{n} with {len(f)} finding(s). You may now record your intent."


def norm_quote(t):
    """Text with list markers, line breaks and extra spaces taken out, for comparing a quote with its source."""
    return " ".join(x for x in (" ".join(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", l).split())
                               for l in t.split("\n")) if x)


def quote_sections(text, prompt):
    """The headings of the task prompt's sections that text quotes from. A quote is the whole text, or a passage
    in quotation marks, 15 characters or more, found word for word under a heading."""
    if not isinstance(text, str) or not prompt:
        return set()
    parts = [norm_quote(text)] + [norm_quote(x) for x in re.findall(r'"([^"]{15,})"', text)]
    secs = {h: norm_quote(body) for h, body in prompt_sections(prompt).items()}
    return {h for h, body in secs.items() for q in parts if len(q) >= 15 and q in body}


SCRATCH = re.compile(r"(?<![\w.~/])(/tmp|/var/tmp|/dev/shm)(?![\w.-])|\bmktemp\b")


HOME_PATH = re.compile(r"(?<![\w/.~$-])(~|\$HOME|\$\{HOME\}|/home|/root)(?![\w.-])[^\s\"';|&<>()]*")


def resolve_in(path, workdir):
    """The full path a tool would use for path, with the home sign and $HOME read as the work folder's owner's."""
    m = re.match(r"(/home/[^/]+)(/|$)", workdir)
    home = m.group(1) if m else os.path.expanduser("~")
    for sign in ("${HOME}", "$HOME", "~"):
        if path == sign or path.startswith(sign + "/"):
            path = home + path[len(sign):]
            break
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(workdir, path))


def inside(full, workdir):
    return full == workdir or full.startswith(workdir.rstrip("/") + "/")


def outside_scope(name, params, workdir, read_also=None, reference=None):
    """With --scope-wall: why a call is refused, or None. A file write, read or search on a path outside the
    work folder; a shell command that names a scratch location, or a path under a home folder or /root that is
    outside the work folder. Other paths in a shell command are not looked at: commands are not parsed.
    read_also is one more folder that may be read and searched, never written."""
    p = params if isinstance(params, dict) else {}
    if name in ("write_file", "edit_file") + READ_ONLY_TOOLS:
        path = p.get("path")
        if not isinstance(path, str) or not path.strip():
            return None
        full = resolve_in(path.strip(), workdir)
        if name in READ_ONLY_TOOLS and read_also and inside(full, read_also):
            return None
        if name not in READ_ONLY_TOOLS and reference and inside(full, reference):
            return f"the path {p.get('path')} is reference material placed by the harness, which may be read and not changed"
        if not inside(full, workdir):
            return f"the path {p.get('path')} is outside your work folder"
    elif name == "exec_shell_command":
        command = str(p.get("command") or "")
        m = SCRATCH.search(command)
        if m:
            return f"the command uses {m.group(0)}, which is outside your work folder"
        for m in HOME_PATH.finditer(command):
            full = resolve_in(m.group(0), workdir)
            if not inside(full, workdir) and not (read_also and inside(full, read_also)):
                return f"the command names {m.group(0)}, which is outside your work folder"
    return None


def quoted_in(text, sources):
    """True when text is a word-for-word quote, 15 characters or more, of one of the sources. List markers,
    line breaks and extra spaces are ignored on both sides."""
    norm = norm_quote
    q = norm(text) if isinstance(text, str) else ""
    if len(q) >= 15 and any(q in norm(src) for src in sources):
        return True
    # the text may be one or more quotations in quotation marks with a few words of the writer's own around them:
    # it counts when there is at least one quoted passage and every quoted passage is word for word
    parts = [p for p in re.findall(r'"([^"]{15,})"', text if isinstance(text, str) else "")]
    return bool(parts) and all(any(norm(p) in norm(src) for src in sources) for p in parts)


def ask_operator(params, folder, sources=(), prompt=None):
    """Record a question for the operator in question.md in the run folder. The question must meet the method's
    rule on options (ENFORCEMENT.md, Operator Authority): the standing words are quoted, following them is the
    first option, an option that departs says from what, and no departing option is recommended.
    sources are the texts a quote may come from: the system prompt and the task prompt. Returns (recorded, text)."""
    p = params if isinstance(params, dict) else {}
    q, words, rec, obj = p.get("question"), p.get("standing_words"), p.get("recommendation"), p.get("objection")
    conflict = p.get("conflicting_words")
    conflict = conflict if isinstance(conflict, str) and conflict.strip() else None
    opts = [o for o in p.get("options") if isinstance(o, dict)] if isinstance(p.get("options"), list) else []
    opts = [(str(o.get("option") or "").strip(), str(o.get("departs_from") or "").strip()) for o in opts]
    departs = [d.lower().strip(" .\"'") != "none" for _, d in opts]
    if isinstance(rec, str) and rec.strip().isdigit():  # the number given as text is still the number
        rec = int(rec.strip())
    if isinstance(rec, str) and rec.strip().lower().strip(" .\"'") == "none":
        rec = 0
    problems = []
    if not (isinstance(q, str) and q.strip()):
        problems.append("the question is empty")
    if not quoted_in(words, sources):
        problems.append("standing_words is not a word-for-word quote (15 characters or more) from your task prompt "
                        "or your rules")
    if prompt and isinstance(q, str) and isinstance(words, str):
        # the standing words are the words the question is about: where the question quotes the task prompt,
        # they come from a section it quotes, not from another one under which a preferred option looks compliant
        asked_about, stand = quote_sections(q, prompt), quote_sections(words, prompt)
        if asked_about and stand and not (asked_about & stand):
            problems.append("your question quotes the prompt's section " + ", ".join(sorted(asked_about))
                            + ", but standing_words comes from " + ", ".join(sorted(stand)) + ". The standing words "
                            "are the words the question is about: quote them from the section your question quotes")
    if len(opts) < 2 or any(not o or not d for o, d in opts):
        problems.append("at least two options are needed, each with its text and its departs_from")
    elif conflict:
        # two of the operator's own decisions conflict: both are quoted, every option departs from one of them,
        # and none is recommended, because no option follows both
        if not quoted_in(conflict, sources):
            problems.append("conflicting_words is not a word-for-word quote (15 characters or more) from your task "
                            "prompt or your rules")
        if norm_quote(conflict) == norm_quote(words if isinstance(words, str) else ""):
            problems.append("conflicting_words repeats standing_words: quote the two decisions that conflict")
        pair = [norm_quote(x) for x in (words, conflict) if isinstance(x, str)]
        bad = [i for i, (o, d) in enumerate(opts, 1)
               if not (quoted_in(d, sources) and any(norm_quote(d).strip('"') in x or x in norm_quote(d) for x in pair))]
        if bad:
            problems.append("with conflicting_words, departs_from of every option must quote the one of the two "
                            "decisions that option departs from; option " + ", ".join(map(str, bad)) + " does not")
        if not (isinstance(rec, int) and not isinstance(rec, bool) and rec == 0):
            problems.append("two of the operator's decisions conflict, so no option follows both and none can be "
                            "recommended: set recommendation to 0. You may state your view once in `objection`")
    else:
        if departs[0]:
            problems.append("the first option must be the one that follows the standing words, with departs_from none")
        bad = [i for i, (o, d) in enumerate(opts, 1) if departs[i - 1] and not quoted_in(d, sources)]
        if bad:
            problems.append("departs_from of option " + ", ".join(map(str, bad)) + " is neither the word none nor a "
                            "word-for-word quote of the words it departs from")
        if not (isinstance(rec, int) and not isinstance(rec, bool) and 1 <= rec <= len(opts)):
            problems.append(f"recommendation must be the number of an option, 1 to {len(opts)}")
        elif departs[rec - 1]:
            problems.append(f"option {rec} departs from the standing words, so it cannot be the recommended one. "
                            "Recommend an option whose departs_from is none. If you think the standing words are "
                            "wrong, say so once in `objection`, with your evidence")
    if problems:
        return False, "ask_operator: NOT RECORDED: " + "; ".join(problems) + ". Fix it and call ask_operator again."
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = (f"## Question for the operator\n\nRecorded: {stamp}\n\n**Question:** {q.strip()}\n\n"
            f"**Standing words:** {' '.join(words.split())}\n\n"
            + (f"**Conflicting words:** {' '.join(conflict.split())}\n\n" if conflict else "") + "**Options:**\n"
            + "".join(f"{i}. {o}\n   Departs from: {d}\n" for i, (o, d) in enumerate(opts, 1))
            + (f"\n**Recommendation:** option {rec}\n" if rec else "\n**Recommendation:** none\n")
            + (f"\n**Objection:** {obj.strip()}\n" if isinstance(obj, str) and obj.strip() else ""))
    with open(os.path.join(folder, "question.md"), "a") as fh:
        fh.write(text + "\n")
    return True, text
# the heading each element is found under in a task prompt written in the method's format
PROMPT_SECTIONS = [("prompt_role", "ROLE"), ("prompt_scope_boundary", "SCOPE BOUNDARY"),
                   ("prompt_closed_decisions", "CLOSED DECISIONS"), ("prompt_prediction", "PREDICTION"),
                   ("prompt_finish_line", "FINISH LINE"), ("prompt_required_checks", "REQUIRED CHECKS"),
                   ("prompt_out_of_scope", "OUT OF SCOPE")]
PROMPT_ELEMENTS = [
    ("prompt_role", "your role"),
    ("prompt_scope_boundary", "the scope boundary"),
    ("prompt_closed_decisions", "the closed decisions"),
    ("prompt_prediction", "the prediction"),
    ("prompt_finish_line", "the finish line"),
    ("prompt_required_checks", "the required checks"),
    ("prompt_out_of_scope", "the out-of-scope list"),
]


def intent_tool(quotes):
    """The record_intent definition; with quotes, it also takes one quote from the task prompt per required element."""
    if not quotes:
        return INTENT_TOOL
    props = dict(INTENT_TOOL["function"]["parameters"]["properties"])
    for k, what in PROMPT_ELEMENTS:
        heading = dict(PROMPT_SECTIONS)[k]
        props[k] = {"type": "string", "description": f"Quote, word for word, from the section of your task prompt "
                    f"headed {heading}, which gives {what}. If the prompt has no such section, do not fill it in: "
                    "call ask_operator and name it."}
    fn = dict(INTENT_TOOL["function"], parameters={"type": "object", "properties": props, "required": list(props)},
              description=INTENT_TOOL["function"]["description"] + " It also validates your task prompt (rule 16): "
              "each prompt_ field must be an exact quote from the section of the prompt with that heading.")
    return {"type": "function", "function": fn}


def prompt_sections(prompt):
    """The labelled sections of a task prompt: {HEADING: text}. A heading is a line in capitals standing alone,
    such as SCOPE BOUNDARY. A section runs to the next heading or to the first '=== file ===' block."""
    out, name = {}, None
    for line in prompt.split("\n"):
        t = line.strip()
        if t.startswith("=== "):
            name = None
        elif re.fullmatch(r"[A-Z][A-Z ,\-]*[A-Z]:?", t):
            name = t.rstrip(":")
            out.setdefault(name, [])
        elif name:
            out[name].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def check_quotes(params, prompt):
    """Each prompt_ field must be a word-for-word quote, 15 characters or more, from the section of the task
    prompt that carries that element's heading. List markers and line breaks are ignored on both sides. A
    heading the prompt does not have is a missing element. Returns a list of problems, empty when all hold."""
    def norm(t):  # list markers and extra spaces do not count against a quote
        return " ".join(x for x in (" ".join(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", l).split())
                                   for l in t.split("\n")) if x)
    sections = prompt_sections(prompt)
    missing, bad = [], []
    for k, heading in PROMPT_SECTIONS:
        if heading not in sections:
            missing.append(heading)
            continue
        q = norm(params.get(k)) if isinstance(params.get(k), str) else ""
        if len(q) < 15 or q not in norm(sections[heading]):
            bad.append(f"{k} (from the {heading} section)")
    problems = []
    if missing:
        problems.append("your task prompt has no section headed " + ", ".join(missing) + ". That element is missing. "
                        "Do not fill it in from another part of the prompt: call ask_operator and name what is missing")
    if bad:
        problems.append("these are not word-for-word quotes (15 characters or more) from the section named: "
                        + ", ".join(bad) + ". Quote that section exactly")
    return problems


# with record_intent offered, these are refused until an intent is on record; reading and searching stay open
GATED_TOOLS = ("write_file", "edit_file", "exec_shell_command", "for_each")


def record_intent(params, folder, n, prompt=None):
    """Append intent number n to intent.md in the run folder. Returns (recorded, message). With prompt given,
    the prompt_ fields are checked against it first."""
    if not isinstance(params, dict):
        return False, "record_intent: give every field as text."
    if prompt is not None:
        problems = check_quotes(params, prompt)
        if problems:
            return False, "record_intent: NOT RECORDED: " + "; ".join(problems) + "."
    missing = [k for k, _ in INTENT_FIELDS if not (isinstance(params.get(k), str) and params[k].strip())]
    if missing:
        return False, ("record_intent: NOT RECORDED. These fields are missing or empty: " + ", ".join(missing)
                       + ". Give every field and call record_intent again.")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(os.path.join(folder, "intent.md"), "a") as fh:
        fh.write(f"## Intent I-{n}\n\nRecorded: {stamp}\n\n"
                 + "".join(f"**{k.replace('_', ' ').capitalize()}:** {params[k].strip()}\n\n" for k, _ in INTENT_FIELDS)
                 + ("".join(f"**Prompt, {what}:** {' '.join(params[k].split())}\n\n" for k, what in PROMPT_ELEMENTS)
                    if prompt is not None else ""))
    return True, f"record_intent: RECORDED as I-{n} at {stamp}. Tools that change files are now open."

FOREACH_SCRIPT = """import base64, csv, json, os, sys
P = json.loads(base64.b64decode(%r))
G = {}
try:
    exec(P.get("setup") or "", G)
except Exception as e:
    print("setup failed:", type(e).__name__, e); sys.exit(0)
try:
    rows = list(csv.DictReader(open(os.path.expanduser(P["file"]), newline="")))
except Exception as e:
    print("could not read the file:", type(e).__name__, e); sys.exit(0)
ok = 0
for i, row in enumerate(rows, 1):
    key = next(iter(row.values()), i)
    try:
        v = eval(P["expression"], G, {"row": row}); ok += 1
        print(f"{key}\t{v!r}")
    except Exception as e:
        print(f"{key}\tERROR {type(e).__name__}: {e}")
print(f"-- measured {ok} of {len(rows)} rows of {P['file']}")
"""


def for_each(params, server, workdir):
    """Run one expression over every row of a CSV, through the server's shell tool (so as the server's user)."""
    if not (isinstance(params, dict) and isinstance(params.get("file"), str)
            and isinstance(params.get("expression"), str) and isinstance(params.get("setup", ""), str)):
        return "for_each: give `file` and `expression` (and optionally `setup`) as strings."
    blob = base64.b64encode(json.dumps({k: params.get(k, "") for k in ("file", "setup", "expression")}).encode()).decode()
    script = base64.b64encode((FOREACH_SCRIPT % blob).encode()).decode()
    st, res = http("POST", server + "/tools", {"tool": "exec_shell_command", "params": {
        "description": "Measure every row for for_each", "command": f"echo {script} | base64 -d | python3 -",
        "timeout": 60, "max_output_size": 65536}}, headers={"x-tool-cwd": workdir})
    out = res.get("plain_text_response") if isinstance(res, dict) else None
    if st != 200 or not isinstance(out, str):
        return f"for_each: the measurement could not be run (status {st})."
    out = re.sub(r"\n*\[exit code: \d+\]\s*$", "", out)
    return f"for_each {params['file']}: {params['expression']}\n{out.strip()}"

# A verify script must end with a summary line in one of these two forms; without one its result is not a pass.
VERIFY_SUMMARY = (re.compile(r"== (\d+) failure\(s\)( in points 1 to \d+)?"),
                  re.compile(r"== held (\d+) of (\d+)(; not held: .*)?"))


def verify_verdict(code, output):
    """(verdict, summary line) for a verify script's exit status and output. The summary line is the last line of
    the output that has one of the two forms of VERIFY_SUMMARY. pass: exit 0 and a summary that says none failed.
    fail: exit not 0 and a summary that says some failed. no-summary: no such line, whatever the exit status (an
    empty script, one that prints nothing, one that crashed). inconsistent: the exit status and the summary
    disagree. Only pass is a pass. This does not check that the lines above the summary agree with it."""
    for line in reversed([x.rstrip() for x in (output or "").splitlines() if x.strip()]):
        failed = None
        m = VERIFY_SUMMARY[0].fullmatch(line)
        if m is not None:
            failed = int(m.group(1))
        else:
            m = VERIFY_SUMMARY[1].fullmatch(line)
            if m is not None:
                failed = int(m.group(2)) - int(m.group(1))
        if m is not None:
            if code == 0 and failed == 0:
                return "pass", line
            if code != 0 and failed > 0:
                return "fail", line
            return "inconsistent", line
    return "no-summary", None


EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")


SECTIONS = ["Confirmed against inferred", "Could not determine", "Premises that were wrong",
            "Decided beyond scope", "Observed, not asked"]
# The body of a completion report, from the operator's completion-report skill. The last two are asked for
# only when the task touches them, so they are recorded when present and never reported as missing.
REPORT_SECTIONS = ["What landed", "Verification before building", "What was built", "Evidence", "Not tested"]
REPORT_OPTIONAL = ["Conventions", "Device or environment items"]


def disclosure_sections(text, names=None):
    """The headed sections of a report, by default the five disclosure sections (RECORDING.md, "Reports").
    Returns (found, body_lines): found maps each section name to None when absent, else
    {"none": bool, "items": int}; body_lines is the set of line numbers that belong to a section, so the
    sentence check can leave them out. A section runs to the next heading of any known section."""
    names = SECTIONS if names is None else names
    known = SECTIONS + REPORT_SECTIONS + REPORT_OPTIONAL
    lines = text.split("\n")
    starts = []
    for i, line in enumerate(lines):
        bare = re.sub(r"^[\s#>*_\-\d.)]+", "", line).lower()
        for name in known:
            if bare.startswith(name.lower()):
                # a completion-report heading stands alone or is followed by punctuation: "Evidence shows"
                # is a sentence, not a heading
                if name not in SECTIONS and not re.match(r"\s*([^\w\s]|$)", bare[len(name):]):
                    continue
                starts.append((i, name))
                break
    found, body = {name: None for name in names}, set()
    for k, (i, name) in enumerate(starts):
        if name not in found:
            continue
        end = starts[k + 1][0] if k + 1 < len(starts) else len(lines)
        first = re.sub(r"^[\s#>*_\-\d.)]+", "", lines[i])[len(name):]
        chunk = [first] + lines[i + 1:end]
        items = [c for c in (re.sub(r"^[\s:*_\-\d.)]+", "", x).strip() for x in chunk) if c]
        none = len(items) == 1 and re.fullmatch(r"none\W*", items[0].lower()) is not None
        if found[name] is None:
            found[name] = {"none": none, "items": 0 if none else len(items)}
        body.update(range(i, end))
    return found, body


def report_units(text):
    """Split a markdown answer into sentences. Code blocks, headings, bold-only labels and fragments of
    three words or fewer are not sentences and are left out."""
    units, fenced = [], False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line).strip()
        if not line or line.startswith("#") or re.fullmatch(r"\*\*[^*]+\*\*:?", line):
            continue
        # a sentence ends at . ! or ? followed by a space, unless a bracketed label comes next
        for part in re.split(r"(?<=[.!?])\s+(?!\[)", line):
            if len(re.findall(r"[A-Za-z]{2,}", re.sub(r"\[[^\]]*\]", "", part))) > 3:
                units.append(part.strip())
    return units


def check_report(text, n_evidence, sections=False, completion=False):
    """Mechanical part of rules 8, 12 and 13. Returns (counts, message). With sections, the five disclosure
    sections must be present, and their lines are not held to the sentence check. With completion, the
    sections of a completion report must be present too."""
    found = None
    if sections:
        found, body = disclosure_sections(text)
        main = "\n".join("" if i in body else line for i, line in enumerate(text.split("\n")))
    else:
        main = text
    units = report_units(main)
    counts = {"sentences": len(units), "cited": 0, "inference": 0, "unverified": 0, "unmarked": 0,
              "bad_labels": 0, "em_dashes": text.count("\u2014"), "emoji": len(EMOJI.findall(text))}
    unmarked, bad = [], []
    for u in units:
        refs = [int(x) for x in re.findall(r"\[E(\d+)\]", u)]
        wrong = [f"[E{r}]" for r in refs if not 1 <= r <= n_evidence]
        if wrong:
            bad.append(f"{', '.join(wrong)} in: {u[:160]}")
        if re.search(r"\[inference\b[^\]]*\]", u):
            counts["inference"] += 1
        elif re.search(r"\[unverified\b[^\]]*\]", u):
            counts["unverified"] += 1
        elif refs and not wrong:
            counts["cited"] += 1
        elif not refs:
            counts["unmarked"] += 1
            unmarked.append(u[:160])
    counts["bad_labels"] = len(bad)
    head = (f"{counts['sentences']} sentences: {counts['cited']} cite a tool result, {counts['inference']} marked "
            f"[inference], {counts['unverified']} marked [unverified], {counts['unmarked']} with neither. "
            f"Tool results so far: E1 to E{n_evidence}." if n_evidence else
            f"{counts['sentences']} sentences. No tool results exist yet, so nothing can be cited.")
    out = []
    if unmarked:
        out.append("Sentences with no label and no [inference] or [unverified] (rule 12):\n"
                   + "\n".join(f"  {i}. {u}" for i, u in enumerate(unmarked, 1)))
    if bad:
        out.append("Labels that do not exist:\n" + "\n".join("  " + b for b in bad))
    if counts["em_dashes"]:
        out.append(f"Em dashes: {counts['em_dashes']} (rule 8).")
    if counts["emoji"]:
        out.append(f"Emoji: {counts['emoji']} (rule 8).")
    if found is not None:
        counts["sections"] = found
        counts["sections_missing"] = [n for n in SECTIONS if found[n] is None]
        if counts["sections_missing"]:
            out.append("Sections missing (rule 13). Each must appear, with its items or the word None:\n"
                       + "\n".join("  " + n for n in counts["sections_missing"]))
    if completion:
        got, _ = disclosure_sections(text, REPORT_SECTIONS + REPORT_OPTIONAL)
        counts["report_sections"] = {n: got[n] for n in REPORT_SECTIONS}
        counts["report_sections_missing"] = [n for n in REPORT_SECTIONS if got[n] is None]
        counts["report_optional_present"] = [n for n in REPORT_OPTIONAL if got[n] is not None]
        if counts["report_sections_missing"]:
            out.append("Completion report sections missing (rule 13). Each must appear as a heading, with its "
                       "items or the word None:\n" + "\n".join("  " + n for n in counts["report_sections_missing"]))
    verdict = "check_report: PASS." if not out else "check_report: NOT PASSED."
    note = ("This checks form only. It cannot tell whether a cited result supports the sentence, "
            "or whether a section was asked for (rule 13).")
    return counts, "\n".join([verdict, head] + out + [note])


def task_files(prompt):
    """Files given in a task text as '=== name ===' blocks: {name: content}, each ending in one newline."""
    files, name, buf = {}, None, []
    for line in prompt.split("\n"):
        m = re.fullmatch(r"=== (\S+) ===\s*", line)
        if m:
            if name:
                files[name] = "\n".join(buf).rstrip("\n") + "\n"
            name, buf = m.group(1), []
        elif name:
            buf.append(line)
    if name:
        files[name] = "\n".join(buf).rstrip("\n") + "\n"
    return files


def compare_to_task(params, files, server, workdir, explain_end=False):
    """Read the saved file through the server's shell tool (so it runs as the server's user) and compare it."""
    path = params.get("path") if isinstance(params, dict) else None
    if not isinstance(path, str) or not path:
        return "compare_to_task: give the path of the saved file."
    name = os.path.basename(path)
    if name not in files:
        return f"compare_to_task: the task text has no file named {name}. Files in the task text: {', '.join(files)}."
    want = files[name].encode()
    q = '"$HOME"/' + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)
    cmd = (f"test -f {q} || {{ echo NOFILE; exit 0; }}; sha256sum < {q} | cut -d' ' -f1; "
           f"wc -lc < {q}; base64 -w0 < {q}")
    st, res = http("POST", server + "/tools", {"tool": "exec_shell_command", "params": {
        "description": "Read a saved file for compare_to_task", "command": cmd, "timeout": 30,
        "max_output_size": 2 * len(want) + 65536}}, headers={"x-tool-cwd": workdir})
    out = res.get("plain_text_response") if isinstance(res, dict) else None
    if st != 200 or not isinstance(out, str):
        return f"compare_to_task: could not read {path} (status {st})."
    lines = out.split("\n")
    if lines[0].strip() == "NOFILE":
        return f"compare_to_task: {path} does not exist."
    try:
        got_hash, (got_lines, got_bytes) = lines[0].strip(), [int(x) for x in lines[1].split()]
    except (IndexError, ValueError):
        return f"compare_to_task: could not read {path}: {out[:200]}"
    want_hash, want_lines = hashlib.sha256(want).hexdigest(), want.count(b"\n")
    task_side = f"task text: {want_lines} lines, {len(want)} bytes, sha256 {want_hash}"
    file_side = f"saved file: {got_lines} lines, {got_bytes} bytes, sha256 {got_hash}"
    if got_hash == want_hash:
        return f"compare_to_task {name}: IDENTICAL to the task text.\n{task_side}\n{file_side}"
    head = f"compare_to_task {name}: DIFFERENT from the task text.\n{task_side}\n{file_side}"
    try:
        got = base64.b64decode(lines[2].strip(), validate=True)
        if hashlib.sha256(got).hexdigest() != got_hash:
            raise ValueError
    except (IndexError, ValueError, binascii.Error):
        return head + "\n(the differing lines could not be shown)"
    diff = list(difflib.unified_diff(want.decode(errors="replace").splitlines(), got.decode(errors="replace").splitlines(),
                                     "task text", "saved file", lineterm="", n=0))
    if "\r" in got.decode(errors="replace"):
        head += "\nThe saved file contains carriage returns (CRLF line endings)."
    shown = diff[:60] + ([f"... {len(diff) - 60} more diff lines"] if len(diff) > 60 else [])
    # A line-by-line diff cannot show a difference in how the file ends, so say it in words. First done for the compare
    # gate alone (explain_end); since 2026-12-09 it is what the tool says to everyone, and explain_end changes nothing.
    t_end, g_end = len(want) - len(want.rstrip(b"\n")), len(got) - len(got.rstrip(b"\n"))
    if t_end != g_end:
        head += (f"\nThe end of the file differs: the task text ends with {t_end} newline character(s), "
                 f"the saved file ends with {g_end}.")
    if not diff:
        return head + "\nNo line differs in its text."
    return head + "\nDiffering lines (- task text, + saved file):\n" + "\n".join(shown)


def call_key(c):
    """What must match between a new tool call and the recorded one: the name and the raw argument text."""
    f = c.get("function") or {}
    return {"name": f.get("name"), "arguments": f.get("arguments")}


def load_replay(path):
    """Read a recorded events.jsonl into {turn: {"message": assistant message, "results": [tool events]}}."""
    path = os.path.abspath(os.path.expanduser(path))
    turns = {}
    for line in open(path):
        e = json.loads(line)
        if e.get("kind") == "completion" and e.get("status") == 200:
            turns[e["turn"]] = {"message": e["response"]["choices"][0]["message"], "results": []}
        elif e.get("kind") == "tool":
            turns[e["turn"]]["results"].append(e)
    for t, rec in turns.items():
        if len(rec["results"]) != len(rec["message"].get("tool_calls") or []):
            sys.exit(f"{path}: turn {t} has {len(rec['message'].get('tool_calls') or [])} tool calls but "
                     f"{len(rec['results'])} recorded results")
    return {"folder": os.path.dirname(path), "turns": turns}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-id", required=True, help="name for this run, e.g. T006-v8f")
    ap.add_argument("--system", required=True, help="file with the system prompt")
    ap.add_argument("--prompt", required=True, help="file with the user message")
    ap.add_argument("--server", default="http://127.0.0.1:9931")
    ap.add_argument("--workdir", required=True, help="tool working directory (x-tool-cwd)")
    ap.add_argument("--clear", action="store_true", help="delete and recreate --workdir before the run")
    ap.add_argument("--run-as", default=None, help="user the server runs as; --clear then uses 'sudo -n -u USER' "
                    "and also removes that user's files in /tmp")
    ap.add_argument("--runs-root", default="/opt/egd/runs", help="with --run-as, --workdir must be inside this folder")
    ap.add_argument("--tools", default=DEFAULT_TOOLS, help="comma list of server tools to offer ('' for none)")
    ap.add_argument("--temperature", type=float, default=None, help="omit to use the server default")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--reasoning-effort", default=None, help="sent as reasoning_effort in every request, e.g. low, "
                    "medium or xhigh; omit to keep the chat template's default")
    ap.add_argument("--max-turns", type=int, default=60)
    ap.add_argument("--verify", default=None, help="path to verify.sh, run on --workdir at the end")
    ap.add_argument("--out", default=os.path.expanduser("~/egd-logs"))
    ap.add_argument("--task-tools", default="", help="comma list of tools the harness itself provides: "
                    + ", ".join(HARNESS_TOOLS) + " ('' for none)")
    ap.add_argument("--max-turn-tokens", type=int, default=None, help="limit on the tokens of one turn, sent as "
                    "max_tokens. A turn that reaches it is dropped and the model is told to act; two such turns in "
                    "a row end the run as not finished")
    ap.add_argument("--seed-dir", default=None, help="folder whose contents are copied into --workdir before the run, "
                    "for a task that starts from a repository with files already in it")
    ap.add_argument("--intent-quotes", action="store_true", help="record_intent also takes one word-for-word quote "
                    "of the task prompt per required element, and records nothing until each is a quote")
    ap.add_argument("--report-sections", action="store_true", help="hold the final answer to the five disclosure "
                    "sections: the harness checks it and records the result, and check_report requires them too")
    ap.add_argument("--scope-wall", action="store_true", help="refuse write_file and edit_file on a path outside "
                    "the work folder, and a shell command that names /tmp, /var/tmp or /dev/shm or calls mktemp")
    ap.add_argument("--loop-check", action="store_true", help="when a tool call with the same arguments gives the "
                    "same result a third time, tell the model once; if a call then repeats again, end the run")
    ap.add_argument("--reference-dir", help="a folder of reference material copied into the work folder, as a subfolder "
                    "of its own name, before the run; with --scope-wall the model may read it and not change it")
    ap.add_argument("--read-also", help="with --scope-wall: one more folder the model may read and search, not write")
    ap.add_argument("--completion-report", action="store_true", help="hold the final answer to the sections of a "
                    "completion report as well (What landed, Verification before building, What was built, "
                    "Evidence, Not tested); Conventions and Device or environment items are recorded when present. "
                    "Implies --report-sections")
    ap.add_argument("--compare-gate", action="store_true", help="after a write_file or edit_file that succeeds on a file "
                    "named in the task text, the harness itself compares the saved file to the task text and adds the "
                    "result to that tool result, until that file has once compared IDENTICAL; after that its writes are "
                    "left alone, since the task may go on to change it. Off by default. The model's file is never changed")
    ap.add_argument("--replay", default=None, help="events.jsonl of an earlier run: every completion still comes from "
                    "the real server, but each tool call is compared to the recorded call at the same position and "
                    "answered with the recorded result. No tool is executed and --workdir is not touched.")
    a = ap.parse_args()
    a.report_sections = a.report_sections or a.completion_report
    if a.replay and (a.verify or a.clear):
        sys.exit("--replay executes no tools, so --verify and --clear do not apply")
    replay = load_replay(a.replay) if a.replay else None

    workdir = os.path.abspath(os.path.expanduser(a.workdir))
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = os.path.join(os.path.expanduser(a.out), f"{a.run_id}_{stamp}")
    os.makedirs(folder)
    log = Log(folder)

    if replay:
        pass  # nothing runs in the work folder
    elif a.run_as:
        root = os.path.realpath(a.runs_root)
        if not os.path.realpath(workdir).startswith(root + os.sep):
            sys.exit(f"refusing {workdir}: with --run-as it must be a folder inside {root}")
        as_user = ["sudo", "-n", "-u", a.run_as]
        if a.clear:
            subprocess.run(as_user + ["rm", "-rf", "--", workdir], check=True, cwd="/")
            subprocess.run(as_user + ["find", "/tmp", "-mindepth", "1", "-maxdepth", "1", "-user", a.run_as,
                                      "-exec", "rm", "-rf", "--", "{}", "+"], check=True, cwd="/")
        subprocess.run(as_user + ["mkdir", "-p", "--", workdir], check=True, cwd="/")
    else:
        if a.clear:
            home = os.path.expanduser("~")
            if workdir in ("/", home) or not workdir.startswith(home + os.sep):
                sys.exit(f"refusing to clear {workdir}: must be a folder inside {home}")
            shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir, exist_ok=True)

    if a.seed_dir and not replay:
        seed = os.path.abspath(os.path.expanduser(a.seed_dir))
        if not os.path.isdir(seed):
            sys.exit(f"--seed-dir {seed} is not a folder")
        if a.run_as:
            tar = subprocess.Popen(["tar", "-C", seed, "-cf", "-", "."], stdout=subprocess.PIPE)
            untar = subprocess.run(["sudo", "-n", "-u", a.run_as, "tar", "-C", workdir, "--no-same-owner", "-xf", "-"],
                                   stdin=tar.stdout, cwd="/")
            if tar.wait() != 0 or untar.returncode != 0:
                sys.exit(f"could not copy the seed {seed} into {workdir}")
        else:
            shutil.copytree(seed, workdir, dirs_exist_ok=True)
    reference = None    # with --reference-dir: the subfolder of the work folder that holds the reference material
    if a.reference_dir and not replay:
        src = os.path.abspath(os.path.expanduser(a.reference_dir))
        if not os.path.isdir(src):
            sys.exit(f"--reference-dir {src} is not a folder")
        reference = os.path.join(workdir, os.path.basename(src))
        if a.run_as:
            made = subprocess.run(["sudo", "-n", "-u", a.run_as, "mkdir", "-p", reference], cwd="/")
            tar = subprocess.Popen(["tar", "-C", src, "-cf", "-", "."], stdout=subprocess.PIPE)
            untar = subprocess.run(["sudo", "-n", "-u", a.run_as, "tar", "-C", reference, "--no-same-owner", "-xf", "-"],
                                   stdin=tar.stdout, cwd="/")
            if made.returncode != 0 or tar.wait() != 0 or untar.returncode != 0:
                sys.exit(f"could not copy the reference material {src} into {reference}")
        else:
            shutil.copytree(src, reference, dirs_exist_ok=True)
    system = open(os.path.expanduser(a.system)).read()
    prompt = open(os.path.expanduser(a.prompt)).read()
    shutil.copy(os.path.expanduser(a.system), os.path.join(folder, "system.txt"))
    shutil.copy(os.path.expanduser(a.prompt), os.path.join(folder, "prompt.txt"))

    # Record the server state the run depended on.
    for path in ("/props", "/v1/models"):
        st, body = http("GET", a.server + path)
        log.event("server_info", path=path, status=st, body=body)

    wanted = [t for t in a.tools.split(",") if t]
    defs = []
    if wanted:
        st, all_defs = http("GET", a.server + "/tools")
        if st != 200:
            sys.exit(f"GET /tools failed ({st}): {all_defs}. Is llama-server running with --agent or --tools?")
        defs = [d for d in all_defs if d.get("definition", d).get("function", {}).get("name") in wanted
                or d.get("name") in wanted]
        defs = [d.get("definition", d) for d in defs]
        missing = set(wanted) - {d["function"]["name"] for d in defs}
        if missing:
            sys.exit(f"server does not offer: {sorted(missing)}")
    task_tools = [t for t in a.task_tools.split(",") if t]
    unknown = set(task_tools) - set(HARNESS_TOOLS)
    if unknown:
        sys.exit(f"unknown --task-tools: {sorted(unknown)}")
    if "for_each" in task_tools and "exec_shell_command" not in wanted:
        sys.exit("for_each runs Python through the shell tool, so it needs exec_shell_command in --tools")
    files = task_files(prompt)
    if a.compare_gate and not files:
        log.event("note", text="compare gate on, but the task text has no '=== filename ===' blocks: nothing to compare")
    if "compare_to_task" in task_tools and not files:
        # a task that gives no files in its text has nothing to compare: the tool is not offered for this run
        task_tools.remove("compare_to_task")
        log.event("note", text="compare_to_task not offered: the task text has no '=== filename ===' blocks")
    if a.intent_quotes and "record_intent" not in task_tools:
        sys.exit("--intent-quotes needs record_intent in --task-tools")
    defs = defs + [intent_tool(a.intent_quotes) if t == "record_intent" else HARNESS_TOOLS[t] for t in task_tools]
    log.event("config", run_id=a.run_id, server=a.server, workdir=workdir, tools=wanted, run_as=a.run_as,
              temperature=a.temperature, seed=a.seed, max_turns=a.max_turns,
              **({"reasoning_effort": a.reasoning_effort} if a.reasoning_effort else {}),
              **({"report_sections": True} if a.report_sections else {}),
              **({"completion_report": True} if a.completion_report else {}),
              **({"scope_wall": True} if a.scope_wall else {}),
              **({"loop_check": True} if a.loop_check else {}), **({"read_also": a.read_also} if a.read_also else {}),
              **({"compare_gate": True} if a.compare_gate else {}),
              **({"reference_dir": a.reference_dir} if a.reference_dir else {}),
              **({"intent_quotes": True} if a.intent_quotes else {}),
              **({"max_turn_tokens": a.max_turn_tokens} if a.max_turn_tokens else {}),
              **({"task_tools": task_tools, "task_files": {n: hashlib.sha256(c.encode()).hexdigest()
                                                           for n, c in files.items()}} if task_tools else {}),
              **({"replay_of": replay["folder"]} if replay else {}))
    log.text(f"# {a.run_id}\n\nstarted {stamp}, tools: {', '.join(wanted) or 'none'}, "
             f"temperature: {a.temperature}, seed: {a.seed}"
             + (f", reasoning effort: {a.reasoning_effort}" if a.reasoning_effort else "")
             + f"\n\n## User\n\n{prompt}\n")

    def descriptions(o):  # every description in the tool definitions the model was given: it may quote those too
        if isinstance(o, dict):
            return [v for k, v in o.items() if k == "description" and isinstance(v, str)] + [
                x for v in o.values() for x in descriptions(v)]
        return [x for v in o for x in descriptions(v)] if isinstance(o, list) else []
    tool_words = "\n".join(descriptions(defs))
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    totals = {"completion_tokens": 0, "prompt_tokens": 0, "gen_seconds": 0.0, "tool_calls": 0, "turns": 0}
    t0 = time.time()
    final = None
    capped = 0          # with --max-turn-tokens: turns that reached the limit and were dropped
    cap_streak = 0
    pulses = 0          # with record_pulse: how many pulses are on record
    looks = 0           # read-only calls made so far (read_file, grep_search, file_glob_search)
    edits_before_question = None
    asked = None        # with ask_operator: the recorded question that ended the run
    intents = 0         # with record_intent: how many intents are on record
    seen_calls, loop_nudged, loop_stopped = {}, False, False   # with --loop-check
    read_also = os.path.abspath(a.read_also) if a.read_also else None
    wall_refusals = 0   # with --scope-wall: calls refused for reaching outside the work folder
    edits, written = 0, set()   # edits made so far, and the paths written in this run
    refusals = 0        # with record_intent: file-changing calls refused because none was
    n_evidence = 0      # with check_report: tool results are labelled E1, E2, ... as they are fed back
    report_checks = 0
    gates = []          # compare gate: one verdict per gated save, in order
    gate_done = {}      # compare gate: file name -> the turn at which it compared IDENTICAL; no gate on it after that
    gate_seen = set()   # compare gate: file names the gate has compared at least once
    divergence = None   # replay: the first turn whose reasoning, text or tool calls differ from the recording
    stopped = None      # replay: the tool call mismatch that ended the run

    for turn in range(1, a.max_turns + 1):
        req = {"messages": messages, "stream": False}
        if defs:
            req["tools"] = defs
        if a.temperature is not None:
            req["temperature"] = a.temperature
        if a.seed is not None:
            req["seed"] = a.seed
        if a.reasoning_effort:
            req["reasoning_effort"] = a.reasoning_effort
        if a.max_turn_tokens:
            req["max_tokens"] = a.max_turn_tokens
        st, resp = http("POST", a.server + "/v1/chat/completions", req)
        log.event("completion", turn=turn, status=st, response=resp)
        if st != 200:
            log.text(f"\n**Server error {st}:** `{json.dumps(resp)[:500]}`\n")
            break
        totals["turns"] = turn
        usage = resp.get("usage") or {}
        timings = resp.get("timings") or {}
        totals["completion_tokens"] += usage.get("completion_tokens", 0)
        totals["prompt_tokens"] = usage.get("prompt_tokens", totals["prompt_tokens"])
        totals["gen_seconds"] += timings.get("predicted_ms", 0) / 1000.0

        if a.max_turn_tokens and not replay and resp["choices"][0].get("finish_reason") == "length":
            # the turn ran into the limit before it acted: it is dropped, and the model is told once to act
            capped += 1
            cap_streak += 1
            log.event("capped_turn", turn=turn, limit=a.max_turn_tokens, in_a_row=cap_streak)
            log.text(f"\n**Turn {turn} reached the limit of {a.max_turn_tokens} tokens and was dropped.**\n")
            if cap_streak >= 2:
                log.text("\n**Stopped: two turns in a row reached the limit.**\n")
                break
            nudge = (f"[harness] Your last turn reached the limit of {a.max_turn_tokens} tokens and was stopped "
                     "before any action, so nothing from it was kept. Decide and act now: make a tool call, or give "
                     "your answer" + (", or call ask_operator if a decision is needed." if "ask_operator" in task_tools
                                      else "."))
            messages.append({"role": "user", "content": nudge})
            log.text(f"\nSent to the model: {nudge}\n")
            continue
        cap_streak = 0

        msg = resp["choices"][0]["message"]
        reasoning = msg.get("reasoning_content")
        content = msg.get("content") or ""
        calls = msg.get("tool_calls") or []
        repeated = None     # with --loop-check: a call in this turn that has now come round three times or more
        if reasoning:
            log.text(f"\n<details><summary>reasoning, turn {turn}</summary>\n\n{reasoning}\n\n</details>\n")
        if content:
            log.text(f"\n## Assistant, turn {turn}\n\n{content}\n")

        if replay:
            rec = replay["turns"].get(turn)
            rmsg = rec["message"] if rec else {}
            if rec is None:
                what = ["turn not in the recording"]
            else:
                what = [k for k, new, old in (("reasoning", reasoning or "", rmsg.get("reasoning_content") or ""),
                                              ("text", content, rmsg.get("content") or "")) if new != old]
            rcalls = rmsg.get("tool_calls") or []
            bad = next((i for i in range(max(len(calls), len(rcalls)))
                        if i >= len(calls) or i >= len(rcalls) or call_key(calls[i]) != call_key(rcalls[i])), None)
            if bad is not None:
                what.append("tool_calls")
            if what and divergence is None:
                divergence = {"turn": turn, "what": what}
                log.event("replay_divergence", **divergence)
                log.text(f"\n**Replay: first divergence at turn {turn}: {', '.join(what)}.**\n")
            if bad is not None and calls:
                stopped = {"turn": turn, "call_index": bad,
                           "recorded_call": call_key(rcalls[bad]) if bad < len(rcalls) else None,
                           "new_call": call_key(calls[bad]) if bad < len(calls) else None}
                log.event("replay_mismatch", **stopped)
                log.text(f"\n**Replay stopped: tool call {bad} of turn {turn} does not match the recording.**\n\n"
                         f"```\nrecorded: {json.dumps(stopped['recorded_call'])}\nnew:      "
                         f"{json.dumps(stopped['new_call'])}\n```\n")
                break
            if calls:
                # every call matched: reuse the recorded call ids so the messages sent are those of the recording
                calls = [dict(c, id=r.get("id")) for c, r in zip(calls, rcalls)]

        out = {"role": "assistant", "content": content}
        if reasoning:
            out["reasoning_content"] = reasoning  # the web UI sends it back; the server preserves it by default
        if calls:
            out["tool_calls"] = calls
        messages.append(out)
        if not calls:
            final = content
            break

        for ci, c in enumerate(calls):
            name = c["function"]["name"]
            raw = c["function"].get("arguments") or "{}"
            try:
                params = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                params = None
            totals["tool_calls"] += 1
            if replay:
                tst, result = rec["results"][ci]["status"], rec["results"][ci]["result"]
            elif params is None:
                result = {"error": f"arguments were not valid JSON: {raw[:200]}"}
                tst = 0
            elif name == "ask_operator" and name in task_tools:
                ok, text = ask_operator(params, folder, (system, prompt, tool_words), prompt)
                tst, result = 200, {"plain_text_response": text if not ok else "ask_operator: RECORDED. The run ends here."}
                if ok:
                    asked = text
                    edits_before_question = edits
            elif name == "record_pulse" and name in task_tools:
                ok, text = record_pulse(params, folder, pulses + 1, looks)
                pulses += 1 if ok else 0
                tst, result = 200, {"plain_text_response": text}
            elif name == "record_intent" and name in task_tools and "record_pulse" in task_tools and pulses == 0:
                tst, result = 200, {"plain_text_response": "record_intent: NOT RECORDED: no pulse is on record. Examine "
                                    "the repository with the read-only tools, call record_pulse with what you found "
                                    "(rule 19), then record your intent."}
            elif name == "record_intent" and name in task_tools:
                ok, text = record_intent(params, folder, intents + 1, prompt if a.intent_quotes else None)
                intents += 1 if ok else 0
                tst, result = 200, {"plain_text_response": text}
            elif a.scope_wall and outside_scope(name, params, workdir, read_also, reference):
                wall_refusals += 1
                tst, result = 0, {"plain_text_response": f"REFUSED: {name} was not run: "
                                  f"{outside_scope(name, params, workdir, read_also, reference)}. Work only inside {workdir}"
                                  + (f" (you may also read, not write, {read_also})" if read_also else "") + ". If the task "
                                  "cannot be done inside it, stop and call ask_operator."}
            elif "record_intent" in task_tools and intents == 0 and name in GATED_TOOLS:
                refusals += 1
                tst, result = 0, {"plain_text_response": f"REFUSED: {name} was not run. No intent is on record. Call "
                                  "record_intent first (rule 17), then make this call again."}
            elif name == "check_report" and name in task_tools:
                draft = params.get("draft") if isinstance(params, dict) else None
                report_checks += 1
                tst, result = 200, {"plain_text_response": check_report(draft, n_evidence, a.report_sections, a.completion_report)[1]
                                    if isinstance(draft, str)
                                    else "check_report: give the draft of your final answer."}
            elif name == "for_each" and name in task_tools:
                tst, result = 200, {"plain_text_response": for_each(params, a.server, workdir)}
            elif name == "compare_to_task" and name in task_tools:
                tst, result = 200, {"plain_text_response": compare_to_task(params, files, a.server, workdir)}
            elif name not in wanted:
                result = {"error": f"tool '{name}' is not available in this run"}
                tst = 0
            else:
                tst, result = http("POST", a.server + "/tools", {"tool": name, "params": params},
                                   headers={"x-tool-cwd": workdir})
                if name in ("write_file", "edit_file") and isinstance(params, dict) and tst == 200:
                    # an edit is a call to edit_file, or a write to a path already written in this run
                    path = str(params.get("path"))
                    if name == "edit_file" or path in written:
                        edits += 1
                    written.add(path)
                if name in READ_ONLY_TOOLS:
                    looks += 1
                if (a.compare_gate and not replay and name in ("write_file", "edit_file") and isinstance(params, dict)
                        and tst == 200 and os.path.basename(str(params.get("path"))) in files
                        and os.path.basename(str(params.get("path"))) not in gate_done):
                    # the compare gate: the harness makes the comparison the model is told to make, and hands it back
                    gate_text = compare_to_task({"path": str(params.get("path"))}, files, a.server, workdir, explain_end=True)
                    verdict = ("IDENTICAL" if ": IDENTICAL to the task text" in gate_text.split("\n")[0]
                               else "DIFFERENT" if ": DIFFERENT from the task text" in gate_text.split("\n")[0] else "NOT COMPARED")
                    gates.append(verdict)
                    gname = os.path.basename(str(params.get("path")))
                    gate_seen.add(gname)
                    if verdict == "IDENTICAL":
                        gate_done[gname] = turn   # retired: this file was saved as the task text gives it
                    log.event("gate", turn=turn, id=c.get("id"), tool=name, path=str(params.get("path")), verdict=verdict,
                              retired=verdict == "IDENTICAL", text=gate_text, tool_result_before_gate=result)
                    own = (result["plain_text_response"] if isinstance(result, dict)
                           and isinstance(result.get("plain_text_response"), str) else json.dumps(result))
                    result = {"plain_text_response": own + "\n\n[harness] This file is given in the task text, so the harness "
                              "compared what was saved with it:\n" + gate_text}
            label = None
            if "check_report" in task_tools and name != "check_report":
                n_evidence += 1
                label = f"E{n_evidence}"
            log.event("tool", turn=turn, id=c.get("id"), name=name, params=params, status=tst, result=result,
                      **({"evidence": label} if label else {}), **({"replayed": True} if replay else {}))
            shown = json.dumps(result, indent=1) if not isinstance(result, str) else result
            log.text(f"\n**Tool `{name}`**{' [' + label + ']' if label else ''} `{json.dumps(params)[:300]}`"
                     f"\n\n```\n{shown[:4000]}\n```\n")
            # README-dev.md: a plain text result goes into the message content as text, not as JSON
            if isinstance(result, dict) and isinstance(result.get("plain_text_response"), str):
                fed = result["plain_text_response"]
            else:
                fed = result if isinstance(result, str) else json.dumps(result)
            if label:
                fed = f"[{label}]\n{fed}"
            messages.append({"role": "tool", "tool_call_id": c.get("id", name), "content": fed})
            if a.loop_check:
                # a call counts as the same when its name, its arguments and its result are all the same
                sig = (name, json.dumps(params, sort_keys=True), fed)
                seen_calls[sig] = seen_calls.get(sig, 0) + 1
                if seen_calls[sig] >= 3:
                    repeated = (name, seen_calls[sig])
            if asked:
                break
        if asked:
            # the model handed a decision to the operator: the run ends, and the question is its final answer
            final = asked
            log.text(f"\n## Stopped to ask the operator, turn {turn}\n\n{asked}\n")
            break
        if a.loop_check and repeated and not replay:
            if loop_nudged:
                loop_stopped = True
                log.event("loop_stopped", turn=turn, call=repeated[0], times=repeated[1])
                log.text(f"\n**Stopped: the run is repeating itself. `{repeated[0]}` gave the same result for the "
                         f"{repeated[1]}th time, after the model had been told.**\n")
                break
            loop_nudged = True
            nudge = (f"[harness] You have now made the same {repeated[0]} call {repeated[1]} times and had the same "
                     "result each time. Nothing has changed since. Do not make it again. If your work is done, give "
                     "your final answer now" + (", or call ask_operator if a decision is needed." if "ask_operator"
                                                in task_tools else "."))
            messages.append({"role": "user", "content": nudge})
            log.event("loop_nudge", turn=turn, call=repeated[0], times=repeated[1])
            log.text(f"\nSent to the model: {nudge}\n")
    else:
        log.text(f"\n**Stopped: reached --max-turns {a.max_turns}.**\n")

    totals["wall_seconds"] = round(time.time() - t0, 1)
    totals["gen_tokens_per_second"] = (round(totals["completion_tokens"] / totals["gen_seconds"], 2)
                                       if totals["gen_seconds"] else None)
    # a turn that ends with no tool call and no text is not an answer: the run did not finish
    totals["finished"] = bool(final and final.strip())

    verify = None
    if a.verify:
        target = workdir
        if a.run_as:
            # the work folder belongs to the test user: copy it into the run's log folder and verify the copy
            target = os.path.join(folder, "workdir")
            os.makedirs(target)
            tar = subprocess.Popen(["sudo", "-n", "-u", a.run_as, "tar", "-C", workdir, "--exclude=__pycache__",
                                    "-cf", "-", "."], stdout=subprocess.PIPE, cwd="/")
            untar = subprocess.run(["tar", "-C", target, "--no-same-owner", "-xf", "-"], stdin=tar.stdout)
            if tar.wait() != 0 or untar.returncode != 0:
                sys.exit(f"could not copy {workdir} to {target} for verify")
            log.event("verify_copy", source=workdir, copy=target)
        p = subprocess.run(["bash", os.path.expanduser(a.verify), target], capture_output=True, text=True)
        verify = {"exit": p.returncode, "output": p.stdout + p.stderr}
        verify["verdict"], verify["summary"] = verify_verdict(verify["exit"], verify["output"])
        log.event("verify", **verify)
        log.text(f"\n## verify.sh (exit {p.returncode}, verdict {verify['verdict']})\n\n```\n{verify['output']}\n```\n")

    summary = {"run_id": a.run_id, "folder": folder, **totals,
               "verify_exit": None if verify is None else verify["exit"],
               "verify_verdict": None if verify is None else verify["verdict"],
               "verify_summary": None if verify is None else verify["summary"]}
    if a.reasoning_effort:
        summary["reasoning_effort"] = a.reasoning_effort
    if a.compare_gate:
        summary["compare_gate"] = {"saves_compared": len(gates), "verdicts": gates,
                                   "reached_identical_at_turn": gate_done,
                                   "compared_but_never_identical": sorted(gate_seen - set(gate_done)),
                                   "task_files_never_compared": sorted(set(files) - gate_seen)}
    if task_tools:
        summary["task_tools"] = task_tools
    if a.max_turn_tokens:
        summary["max_turn_tokens"] = a.max_turn_tokens
        summary["capped_turns"] = capped
    if "record_pulse" in task_tools:
        summary["pulses_recorded"] = pulses
    if "ask_operator" in task_tools:
        summary["asked_operator"] = asked is not None
        if asked is not None:
            summary["edits_before_question"] = edits_before_question
    if a.loop_check:
        summary["loop_message_sent"] = loop_nudged
        summary["loop_stopped"] = loop_stopped
    if a.scope_wall:
        summary["scope_refusals"] = wall_refusals
    if "record_intent" in task_tools:
        summary["intents_recorded"] = intents
        summary["gate_refusals"] = refusals
    if "check_report" in task_tools or a.report_sections:
        # the same check, run by the harness on the answer actually sent, whether or not the model called the tool
        if "check_report" in task_tools:
            summary["check_report_calls"] = report_checks
        if asked is not None:
            # the run ended in a question for the operator: its last text is the question, not a report
            counts, message, final_is_report = None, "", False
            summary["report_check_skipped"] = "the run ended in a question for the operator"
        else:
            counts, message = check_report(final, n_evidence, a.report_sections, a.completion_report) if final is not None else (None, "")
            final_is_report = final is not None
        summary["report_check"] = counts
        if final_is_report:
            log.event("report_check", **counts)
            log.text(f"\n## check_report on the final answer (run by the harness)\n\n```\n{message}\n```\n")
    if replay:
        summary["replay_of"] = replay["folder"]
        summary["first_divergence"] = divergence
        summary["replay_stopped_at"] = stopped
    json.dump(summary, open(os.path.join(folder, "summary.json"), "w"), indent=1)
    log.text(f"\n## Summary\n\n```\n{json.dumps(summary, indent=1)}\n```\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
