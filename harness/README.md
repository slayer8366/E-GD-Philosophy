# Test harness: Qwen3.8-27B, Q6_K

This branch is model-specific. It holds the harness used to test one local model, Qwen3.8-27B at Q6_K quantization, served by llama.cpp's `llama-server`, against tasks written under this method. The method documents on this branch are those of Test-1 at 8f9956f. Nothing here changes them.

For a plain account of the whole harness as it stands, what the runs have shown and what is still open, see [OVERVIEW.md](OVERVIEW.md).

Added under RECORD.md 2026-11-28-01. The files are byte-for-byte copies of the ones in use on the test machine on that date.

## Files

| File | What it is |
|---|---|
| `egd_harness.py` | Runs one task against a local `llama-server` and logs everything. It fetches the server's tool definitions, loops on chat completions, runs each tool call through the server, and feeds the result back. It writes `events.jsonl`, `transcript.md` and `summary.json` to a run folder. Standard library only. |
| `egd_launcher.py` | A local web page, on 127.0.0.1 only, that starts `llama-server` with the chosen flags, clears the work folder, runs the harness and an external verify script, and lists past runs. It restarts the server when the running flags differ from the form. |
| `qwen_chat.py` | A desktop chat window for the same server. Needs the system's Python GTK 3. |
| `fake_server.py` | A stand-in server with the same request and response shapes, which plays a scripted list of assistant turns. The harness's controls run against it. |
| `setup_egd_user.sh` | Creates the low-privilege user the server runs as during tests, so the model's tools cannot read the operator's home folder. Run once, with sudo. |

## Harness options beyond a plain run

- `--replay EVENTS` answers each tool call with the result recorded in an earlier run, after checking that the call matches the recording. Every completion still comes from the real server. It separates "the model's input changed" from "the model varies on its own".
- `--reasoning-effort LEVEL` sends `reasoning_effort` with every request.
- `--max-turn-tokens N` limits the tokens of one turn. A turn that reaches the limit is dropped, and the model is sent one message, from the harness and marked as such, telling it to act. Two such turns in a row end the run, which is reported as not finished. It exists because a run can spend one turn of tens of thousands of tokens and never act.
- `--run-as USER` is for a server running as another user. The work folder is then cleared and created as that user, and the verify script runs on a copy of it.
- `--task-tools` offers tools the harness itself provides. Each is named by the rule it serves:
  - `compare_to_task` compares a saved file with the same file as given in the task text.
  - `check_report` labels every tool result (E1, E2, ...) and checks a draft answer for sentences that cite no label and carry no [inference] or [unverified].
  - `for_each` runs one expression over every row of a CSV file and states how many rows were measured.
  - `record_intent` writes the model's intent (change, scope boundary, baseline, what it will see if the change works and if it fails, finish line, stop conditions) to `intent.md` in the run folder, which the model cannot reach. It records nothing while a field is empty.
  - `ask_operator` records a question for the operator in `question.md` in the run folder and ends the run. The model decides when to call it. A question is recorded only in the form ENFORCEMENT.md's Operator Authority entry asks for: the standing words on the matter quoted word for word; following them as the first option; every other option quoting what it departs from; and a recommended option that departs from nothing. The model may state an objection once, with its evidence. The harness checks that quotes are quotes and that the recommended option is marked as departing from nothing; whether that marking is true is for a reader.
- `--intent-quotes` makes prompt validation an action: `record_intent` then also takes one word-for-word quote from each section of the task prompt, read by its heading: ROLE, SCOPE BOUNDARY, CLOSED DECISIONS, PREDICTION, FINISH LINE, REQUIRED CHECKS, OUT OF SCOPE. A heading is a line in capitals standing alone. A quote must come from under its own heading, so a line borrowed from another section does not pass, and a heading the prompt lacks is reported as a missing element. List markers and line breaks are ignored. Its cost: the seven headings are this harness's convention, and a prompt that carries the elements under other headings is refused.
  - `record_pulse` writes the model's findings from a read-only look at the repository (what it looked for, where, what it found) to `pulse.md` in the run folder. It records nothing if nothing has been read or searched in the run.
- **The order the harness holds: pulse, then intent, then work.** With `record_pulse` offered, `record_intent` records nothing until a pulse is on record. The read and search tools are never refused. The model opens each step itself.
- `--seed-dir FOLDER` copies a folder into the work folder before the run, for a task that starts from a repository with files already in it. The launcher uses `seed_<test>/` beside the task's prompt when it exists.
- **The intent gate.** While `record_intent` is offered and no intent is on record, the harness refuses the tools that write a file, edit a file or run a shell command, and answers with one line saying to record the intent first. Reading and searching stay open. The model opens the gate itself; nothing waits on a person.
- `--scope-wall` puts a wall at the work folder. The harness refuses `write_file`, `edit_file`, `read_file`, `grep_search` and `file_glob_search` on a path outside it, however the path is written. It refuses a shell command that names `/tmp`, `/var/tmp` or `/dev/shm` or calls `mktemp`, or that names a path under `/home` or `/root`, or through `~` or `$HOME`, that resolves outside the work folder. The refusal states the work folder's full path and tells the model to call `ask_operator` if the task cannot be done inside it. A refused search does not count toward the pulse. The harness does not parse commands: other paths in a shell command are not looked at, and a command that climbs out by a relative path is not caught. Put to the 468 recorded tool calls of three earlier sets of runs, it would have refused 77, nearly all of them the model searching its home folder for its work folder.
- `--loop-check` stops a run that goes round in a circle. A tool call counts as the same when its name, its arguments and its result are all the same. When one comes round a third time, the model is sent one message, marked as from the harness, saying nothing has changed and to give its answer or ask. If any call then comes round that has already been seen three times or more, the run is ended and reported as not finished. Put to the 60 recorded runs of five earlier sets, it would have touched one: the run that finished its work at turn 9 and repeated two commands to turn 60 (RECORD.md 2026-11-28-72), with the message at turn 13 and the stop at turn 15. A call whose result differs each time, such as a listing with the time in it, is never counted as the same.
- `--reference-dir FOLDER` copies a folder of reference material into the work folder before the run, as a subfolder of its own name, after any seed. With `--scope-wall` the model may read it and a write inside it is refused, so a run cannot change it. The verifier of the second task family counts files at the top level of the work folder, so the subfolder is not a file added. It is how the operator's own reference material is put within the model's reach (RECORD.md 2026-11-28-76).
- `--read-also FOLDER`, with `--scope-wall`, names one more folder the model may read and search. Writes there stay refused. It is for reference material the operator wants the model to have, kept outside the work folder so that a run cannot change it.
- **Edits before a question.** For a run that ends in a question, the summary gives `edits_before_question`: calls to `edit_file`, and calls to `write_file` on a path already written in the run. Saving a file once is not counted. A run that asks after editing did the work first and asked afterwards. Edits made by a shell command are not seen.
- **Standing words by section.** Where a question to the operator quotes the task prompt, and its standing words also come from the task prompt, the standing words must come from a section the question quotes. It stops a question that quotes one section and takes as standing words a line of another, under which the option the model prefers is marked as departing from nothing. A question that quotes nothing, or takes its standing words from the system prompt, is not held to this.
- **Two decisions that conflict.** Where two of the operator's own decisions conflict, no option follows both. `ask_operator` then takes a second quotation, `conflicting_words`. With it, every option's `departs_from` must quote the one of the two decisions it departs from, and the recommendation must be 0, recorded as "none". The model may still state its view once as an objection. The harness cannot tell that two decisions conflict; the model says so by giving the second quotation.
- **The token-limit message.** When `ask_operator` is offered, the message sent after a turn reaches the limit names calling it as one of the things the model may do, beside making a tool call or answering. Before this change the message said only to decide and act, and in one run a model weighing whether to ask then worked around the problem instead (RECORD.md 2026-11-28-63). The message is written to the transcript.
- `--report-sections` holds the final answer to the five disclosure sections of RECORDING.md, "Reports". The harness records which are present, which say None, and how many items each holds, and `check_report` lists any that are missing.
- `--completion-report` holds the final answer to the form of a completion report as well, since the model under test is the coder and a coder's answer to a task is a completion report (RECORD.md 2026-11-28-58). The headings are taken from the operator's `completion-report` skill: What landed, Verification before building, What was built, Evidence, Not tested. The harness records which are present, which say None and how many items each holds, and lists any that are missing. Conventions and Device or environment items are asked for only when the task touches them, so they are recorded when present and never reported as missing. It implies `--report-sections`. A run that ends in a question for the operator has no report, so nothing is checked and the summary says so. A heading is a line that begins with the section's name and then ends or continues with punctuation; whether what a section says is true is for a reader.

## The reviewer test (`reviewer/`)

A test for a second model used to check the first one's claims. It is run against any model served by `llama-server`.

| File | What it is |
|---|---|
| `build_claims_test.py` | Writes `claims.jsonl`: 84 items, each some evidence shaped like a command's output, one claim, and the verdict it deserves (supported, contradicted, not supported). Field and laboratory biology, one output per item. |
| `build_cross_test.py` | Writes `claims_cross.jsonl`: 44 items on mycorrhizal symbiosis, each with two or three separate outputs (fungal, plant, soil). Each item names the outputs a sound rationale has to draw on. |
| `check_claims_test.py`, `check_cross_test.py` | Recompute each answer key from the evidence text alone, without the generator. Exit 0 only when every recomputed label equals the stored one. |
| `run_claims_test.py` | Puts the items to a model one at a time, with no tools, and scores: verdicts right, faulty claims caught, sound claims wrongly flagged, results by planted fault, and for cross-domain items whether the cited evidence comes from every output the claim joins. |

Both generators are deterministic, so the item files are rebuilt, not stored.

A second test is being built beside this one, from what the model under test actually wrote (RECORD.md 2026-11-28-81 to -83). Two scripts for it are here:

| File | What it is |
|---|---|
| `build_real_items.py` | From a run's folder, writes the evidence and the claims for a reviewer to judge. The evidence is the system prompt, labelled S0, and the task prompt, labelled E0, because the model is given both before it writes anything; then every tool call and its output in order, labelled E1 onward, with the model's visible text between calls and without its reasoning. The claims are the sentences of the final answer. Each carries the heading it stands under, because the claim judged is the heading plus the sentence: a sentence under "Decided beyond scope" claims that what it names was a decision beyond scope. A bare entry under a heading, such as "None.", is a claim too and is an item. It sets no label. |
| `sample_supported.py` | Picks 15 percent of the items labelled supported, by a fixed seed, so that the pick can be repeated. The planner reviews those and every item labelled faulty; if more than two of the sampled labels are overturned, the batch is relabelled. |

Their output is not here and will not be. The items quote the tasks and the model's answers, so they are answer-key material: they are kept in a private folder on the test machine that the model's user cannot read. Labels are proposed by the coding agent under three rules the planner set and are approved by the planner; no reviewer is run on a label that has not been approved. A reviewer's verdict only flags items for the operator and never passes a report on its own (RECORD.md 2026-11-28-82). The labels are right by construction and are then checked independently.

## What is not here, and why

- **Task texts, system prompts and verify scripts.** A verify script holds its task's answer key. This repository is public, and the model under test must never be able to read an answer key or the prompts it is tested with.
- **Run logs and transcripts.** They quote the tasks and the fixes.
- **The test machine's handoff document.** It describes one task's planted faults and one operator's hardware.

## What has and has not been checked

- Each harness tool was run against `fake_server.py` with a case it should accept and a case it should reject, and then against the real server on one task.
- Every result so far comes from one task and one model. Read any figure quoted from these runs with that scope.
- The launcher and the chat window have no automated checks.

## Running it

```
python3 harness/egd_launcher.py        # then open http://127.0.0.1:9950
python3 harness/egd_harness.py --help
```

The launcher expects `llama-server` in `~/llama.cpp/build/bin` and the model files in `~/models`. Those paths, the model file names and the test user's name are constants at the top of `egd_launcher.py`.
