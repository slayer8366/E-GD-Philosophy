#!/usr/bin/env python3
"""egd_launcher.py: local page that starts llama-server with the chosen flags and runs E-GD tests.

  python3 ~/egd_harness/egd_launcher.py        then open http://127.0.0.1:9950

Standard library only. Listens on 127.0.0.1 only. The page loads nothing from the network.
The launcher owns llama-server: it restarts it when the running flags differ from the form.
With the test user (see setup_egd_user.sh) the server runs as that user, outside your home.
"""
import argparse, glob, grp, hashlib, json, os, pwd, re, socket, subprocess, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
PORT = 9950
REFERENCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice")   # copied into the work folder as voice/
SERVER_URL = "http://127.0.0.1:9931"
HARNESS = os.path.join(HERE, "egd_harness.py")
LOGS = os.path.join(HOME, "egd-logs")
BUILD_BIN = os.path.join(HOME, "llama.cpp/build/bin")
MODEL = os.path.join(HOME, "models/Qwen3.8-27B-UD-Q6_K.gguf")
MMPROJ = os.path.join(HOME, "models/mmproj-F16.gguf")
# The model setting (record 2026-11-28-113). Which model is the default is DEFAULT_MODEL, below the list.
# A split model lists every file in "files"; -m names the first, and llama.cpp finds the rest beside it.
QWEN4_QUANT = "UD-Q5_K_XL"
MODELS = {
    "qwen3.8": {"build_bin": BUILD_BIN, "opt_bin": "llama-bin", "model": MODEL, "files": [MODEL],
                "mmproj": MMPROJ, "extra": []},
    "qwen4": {"build_bin": os.path.join(HOME, "llama.cpp-qwen4/build/bin"), "opt_bin": "llama-bin-qwen4",
              "model": os.path.join(HOME, f"models/Qwen4-35B-A3B-{QWEN4_QUANT}-00001-of-00002.gguf"),
              "files": [os.path.join(HOME, f"models/Qwen4-35B-A3B-{QWEN4_QUANT}-0000{i}-of-00002.gguf") for i in (1, 2)],
              "mmproj": os.path.join(HOME, "models/Qwen4-35B-A3B-mmproj-F16.gguf"),
              # the n-gram table stays in system RAM (the operator's decision of 2026-12-07)
              "extra": ["-ot", "per_layer_token_embd=CPU"]},
}
# The default model: what the page starts on, and what the chat window starts on when no server is running. A
# request that names no model is refused, not given this. The operator's decision of 2026-12-09 (record
# 2026-11-28-138); before, the page started on "qwen3.8" and a request with no model silently got it.
DEFAULT_MODEL = "qwen4"
TEST_USER = "egdmodel"
OPT = "/opt/egd"
ALL_TOOLS = ["exec_shell_command", "read_file", "write_file", "edit_file", "grep_search", "file_glob_search", "get_info"]

CAP_FILES = "/sys/class/drm/card*/device/hwmon/hwmon*/power1_cap"
CAP_WANT = 250000000
# What a request to this launcher may ask for (record 2026-11-28-133). Both are off unless the launcher is started
# with the flag of the same name; nothing a request sends can turn them on.
ALLOW = {"unisolated": False, "any_prompt_folder": False}

state = {"busy": False, "log": [], "last": None}
lock = threading.Lock()


def say(msg):
    line = time.strftime("%H:%M:%S ") + msg
    with lock:
        state["log"].append(line)
        del state["log"][:-400]
    print(line, flush=True)


def cap_problem():
    """Why no model may be loaded now, or None: the GPU power cap must read 250 W before every run. The one check,
    used by a run, by a server start and by the chat window."""
    try:
        caps = [int(open(f).read()) for f in sorted(glob.glob(CAP_FILES))]
    except (OSError, ValueError) as e:
        return f"could not read the GPU power cap ({e})."
    if caps != [CAP_WANT]:
        return f"the GPU power cap reads {caps}, not [{CAP_WANT}] (250 W). Set it with: sudo amd-smi set -o 250 ppt0"
    return None


def peer_uid(peer, local):
    """The user id that owns the other end of a loopback TCP connection, from the kernel's table of sockets, or None
    when no such socket is listed. peer and local are (address, port) as this end sees them."""
    row = lambda a: "%08X:%04X" % (int.from_bytes(socket.inet_aton(a[0]), "little"), a[1])
    try:
        for line in open("/proc/net/tcp").read().splitlines()[1:]:
            f = line.split()
            if f[1] == row(peer) and f[2] == row(local):
                return int(f[7])
    except (OSError, ValueError, IndexError):
        pass
    return None


def others_can_write(st):
    """True when someone other than this user could change the thing: another owner, the write bit for others, or the
    write bit for a group that is not this user's own group with nobody else in it."""
    me = pwd.getpwuid(os.getuid())
    if st.st_uid != me.pw_uid or st.st_mode & 0o002:
        return True
    if st.st_mode & 0o020:
        g = grp.getgrgid(st.st_gid)
        return st.st_gid != me.pw_gid or any(m != me.pw_name for m in g.gr_mem) or any(
            u.pw_gid == st.st_gid and u.pw_uid != me.pw_uid for u in pwd.getpwall())
    return False


def path_problem(path, top):
    """Why path is not safe to take a prompt, a script or seed files from, or None. Its real path (links followed)
    must lie under top, and it and every folder from top down to it must be changeable by this user alone."""
    real, top = os.path.realpath(path), os.path.realpath(top)
    if not (real == top or real.startswith(top + os.sep)):
        return f"{path} is outside {top}" + (f" (it is a link to {real})" if real != os.path.abspath(path) else "")
    at = top
    for part in [None] + os.path.relpath(real, top).split(os.sep):
        at = at if part in (None, ".") else os.path.join(at, part)
        try:
            if others_can_write(os.stat(at)):
                return f"{at} can be changed by another user"
        except OSError as e:
            return f"{at} cannot be read ({e.strerror})"
    return None


def folder_problem(cfg, base=None, home=None):
    """Why a run may not take its files from cfg's prompt folder, or None. The folder must be inside the launcher's
    own folder; the system prompt, the task, the verify script and the seed files it supplies may be links, but only
    to places under this user's home; and none of it may be changeable by anyone else."""
    base, home, d = base or HERE, home or HOME, cfg["prompt_dir"]
    if os.path.realpath(d) == os.path.realpath(base):
        return f"{d} is the launcher's own folder, not a prompt folder"
    p = path_problem(d, base)
    if p:
        return p
    files = [os.path.join(d, f"system-{cfg['system']}.txt"), os.path.join(d, f"{cfg['test']}_prompt.txt")]
    v = scan_prompt_dir(d)["verify"].get(cfg["test"]) if cfg["verify"] else None
    files += [v] if v else []
    for root, dirs, names in os.walk(os.path.join(d, f"seed_{cfg['test']}")):
        files += [root] + [os.path.join(root, n) for n in names]
    for f in files:
        p = path_problem(f, home) if os.path.exists(f) else None   # a file that is not there is reported by the run
        if p:
            return p
    return None


def request_problem(cfg, run):
    """Why a request over HTTP is refused, or None. Not consulted by code that calls ensure_server itself."""
    if not cfg["isolated"] and not ALLOW["unisolated"]:
        return ("refused: this would run the model's tools under your own account. Tick 'Run as test user', or start "
                "the launcher with --allow-unisolated")
    if run and not ALLOW["any_prompt_folder"]:
        p = folder_problem(cfg)
        if p:
            return f"refused: the prompt folder is not safe: {p}. (Started with --allow-any-prompt-folder, the launcher does not check.)"
    return None


def test_user_ready():
    try:
        pwd.getpwnam(TEST_USER)
    except KeyError:
        return False
    return os.path.isdir(OPT + "/runs") and subprocess.run(
        ["sudo", "-n", "-u", TEST_USER, "true"], capture_output=True, cwd="/").returncode == 0


def default_prompt_dir():
    hits = sorted(glob.glob(f"/media/{pwd.getpwuid(os.getuid()).pw_name}/*/EGD Verify"))
    return hits[0] if hits else ""


STANDING = os.path.join(HERE, "standing-settings.json")


def standing():
    # the stored standing settings, read afresh on every request: the page fills its controls from this and keeps no copy
    try:
        raw = open(STANDING, "rb").read()
        d = json.loads(raw)
        return {"exists": True, "sha256": hashlib.sha256(raw).hexdigest(), "record_entry": d["header"]["record_entry"], "tasks": d["tasks"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {"exists": False, "tasks": {}}


def proc_table():
    """{pid: (parent pid, user id, name, start time)} for every process that can be read."""
    out = {}
    for p in glob.glob("/proc/[0-9]*"):
        try:
            after = open(p + "/stat").read().rsplit(")", 1)[1].split()
            if after[0] != "Z":   # exited and not yet reaped by its parent: not a running process
                out[int(p[6:])] = (int(after[1]), os.stat(p).st_uid, open(p + "/comm").read().strip(), after[19])
        except (OSError, IndexError, ValueError):
            continue
    return out


def test_user_leftovers():
    """Processes of the test user other than the running model server itself. Between runs the server has no
    children, so one still attached to it is a tool command that never ended, and is not spared."""
    try:
        uid = pwd.getpwnam(TEST_USER).pw_uid
    except KeyError:
        return {}
    s = find_server()
    return {pid: v for pid, v in proc_table().items() if v[1] == uid and not (s and pid == s["pid"])}


def stop_test_user_leftovers(when):
    """Stop every process the test user has left running, so nothing started in one run is alive in the next or
    after the launcher goes idle. Returns how many were stopped; raises if any survives."""
    found = test_user_leftovers()
    if not found:
        say(f"{when}: no leftover processes of {TEST_USER}")
        return 0
    r = subprocess.run(["sudo", "-n", "-u", TEST_USER, "kill", "-KILL"] + [str(p) for p in found],
                       capture_output=True, text=True, cwd="/")
    for _ in range(10):
        time.sleep(0.2)
        now = proc_table()
        left = [p for p, v in found.items() if p in now and now[p][3] == v[3]]
        if not left:
            break
    names = ", ".join(sorted({v[2] for v in found.values()}))
    if left:
        raise RuntimeError(f"{when}: could not stop {len(left)} of {len(found)} leftover process(es) of {TEST_USER} "
                           f"(pids {left}; kill said: {r.stderr.strip() or 'nothing'})")
    say(f"{when}: stopped {len(found)} leftover process(es) of {TEST_USER}: {names}")
    return len(found)


VERDICT_WORDS = {"pass": "verdict pass", "fail": "verdict fail", "no-summary": "verdict NO-SUMMARY (not a pass)",
                 "inconsistent": "verdict INCONSISTENT (not a pass)"}


def verify_words(summary):
    """The end of the launcher's line for a finished run: verify's exit status and the harness's verdict on it."""
    if summary.get("verify_exit") is None:
        return "verify exit None"
    return f"verify exit {summary['verify_exit']}, " + VERDICT_WORDS.get(summary.get("verify_verdict"), "verdict MISSING (not a pass)")

def scan_prompt_dir(d):
    out = {"dir": d, "exists": os.path.isdir(d), "tests": [], "systems": [], "verify": {}}
    if not out["exists"]:
        return out
    for f in sorted(os.listdir(d)):
        m = re.fullmatch(r"(T\d+)_prompt\.txt", f)
        if m:
            out["tests"].append(m.group(1))
        m = re.fullmatch(r"system-(.+)\.txt", f)
        if m:
            out["systems"].append(m.group(1))
    out["systems"].sort(key=lambda v: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", v)])
    for t in out["tests"]:
        own = os.path.join(d, f"verify_{t}.sh")
        if os.path.isfile(own):
            out["verify"][t] = own
        elif t == "T006" and os.path.isfile(os.path.join(d, "verify.sh")):
            out["verify"][t] = os.path.join(d, "verify.sh")
    return out


# ---------- llama-server ----------

def find_server():
    """Return {pid, user, argv} of the running llama-server, or None."""
    for p in glob.glob("/proc/[0-9]*"):
        try:
            if open(p + "/comm").read().strip() != "llama-server":
                continue
            argv = open(p + "/cmdline").read().split("\0")[:-1]
            if not argv:
                continue  # exited but not yet reaped by its parent: not a running server
            return {"pid": int(p[6:]), "user": pwd.getpwuid(os.stat(p).st_uid).pw_name, "argv": argv}
        except (OSError, KeyError):
            continue
    return None


def server_argv(cfg):
    iso = cfg["isolated"]
    m = MODELS[cfg["model"]]
    exe = (OPT + "/" + m["opt_bin"] + "/llama-server") if iso else os.path.join(m["build_bin"], "llama-server")
    model = (OPT + "/models/" + os.path.basename(m["model"])) if iso else m["model"]
    mmproj = (OPT + "/models/" + os.path.basename(m["mmproj"])) if iso else m["mmproj"]
    argv = [exe, "-m", model, "--mmproj", mmproj, "-ngl", "99", "-c", "131072", "--jinja"]
    if cfg["agent"]:
        argv.append("--agent")
    elif cfg["tools"]:
        argv += ["--tools", ",".join(cfg["tools"])]
    argv += ["--spec-type", "draft-mtp", "--spec-draft-n-max", str(cfg["n_max"]), "--parallel", "1"]
    return argv + m["extra"]


def healthy():
    try:
        with urllib.request.urlopen(SERVER_URL + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def stop_server():
    s = find_server()
    if not s:
        return
    say(f"stopping llama-server pid {s['pid']} (user {s['user']})")
    me = pwd.getpwuid(os.getuid()).pw_name
    cmd = ["kill", str(s["pid"])] if s["user"] == me else ["sudo", "-n", "-u", s["user"], "kill", str(s["pid"])]
    r = subprocess.run(cmd, capture_output=True, text=True, cwd="/")
    if r.returncode != 0:
        raise RuntimeError(f"could not stop the server: {r.stderr.strip()}")
    for _ in range(240):
        if not find_server():
            return
        time.sleep(0.5)
    raise RuntimeError("the server did not stop within 120 s")


def sync_for_test_user(cfg):
    """Copy the build and hard-link the models into /opt/egd so the test user can read them."""
    m = MODELS[cfg["model"]]
    os.makedirs(OPT + "/" + m["opt_bin"], exist_ok=True)
    subprocess.run(["cp", "-a", "-u", m["build_bin"] + "/.", OPT + "/" + m["opt_bin"] + "/"], check=True)
    for src in m["files"] + [m["mmproj"]]:
        dst = OPT + "/models/" + os.path.basename(src)
        if not (os.path.exists(dst) and os.path.samefile(src, dst)):
            if os.path.lexists(dst):
                os.remove(dst)
            os.link(src, dst)


def ensure_server(cfg):
    want = server_argv(cfg)
    want_user = TEST_USER if cfg["isolated"] else pwd.getpwuid(os.getuid()).pw_name
    s = find_server()
    if s and s["argv"] == want and s["user"] == want_user and healthy():
        say("server already running with the requested flags")
        return s
    if s:
        stop_server()
    os.makedirs(LOGS + "/server", exist_ok=True)
    logf = open(os.path.join(LOGS, "server", time.strftime("llama-server-%Y%m%d-%H%M%S.log")), "w")
    if cfg["isolated"]:
        sync_for_test_user(cfg)
        cmd = ["sudo", "-n", "-H", "-u", TEST_USER, "env",
               "LD_LIBRARY_PATH=" + OPT + "/" + MODELS[cfg["model"]]["opt_bin"]] + want
        cwd = OPT + "/runs"
    else:
        cmd, cwd = want, os.path.join(HOME, "egd-runs")
        os.makedirs(cwd, exist_ok=True)
    say("starting: " + " ".join(want) + f"  (user {want_user}, log {logf.name})")
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    for _ in range(300):
        if healthy():
            s = find_server()
            if not s or s["argv"] != want or s["user"] != want_user:
                raise RuntimeError(f"server is up but does not match the request: {s}")
            say(f"server ready, pid {s['pid']}")
            return s
        if proc.poll() is not None:
            raise RuntimeError(f"llama-server exited with code {proc.returncode}, see {logf.name}")
        time.sleep(1)
    raise RuntimeError("server did not become healthy within 300 s")


# ---------- runs ----------

def clean_cfg(c):
    # A request must name its model. None is assumed: DEFAULT_MODEL is what the page and the chat window offer
    # first, never what an incomplete request silently gets (record 2026-11-28-138).
    if not isinstance(c, dict) or not str(c.get("model") or "").strip():
        raise ValueError(f"no model named: a request must name its model (known: {', '.join(MODELS)})")
    cfg = {
        "model": str(c["model"]),
        "prompt_dir": str(c.get("prompt_dir", "")),
        "test": str(c.get("test", "")),
        "system": str(c.get("system", "")),
        "temperature": None if c.get("temperature") in ("", None) else float(c["temperature"]),
        "seed": None if c.get("seed") in ("", None) else int(c["seed"]),
        "n_max": int(c.get("n_max", 2)),
        "compare": bool(c.get("compare", False)),  # offer the harness's compare_to_task tool
        "report": bool(c.get("report", False)),    # offer the harness's check_report tool and label tool results
        "foreach": bool(c.get("foreach", False)),  # offer the harness's for_each tool
        "pulse": bool(c.get("pulse", False)),      # offer record_pulse: no intent is recorded before a pulse
        "quotes": bool(c.get("quotes", False)),    # record_intent also requires a quote of each prompt element
        "ask": bool(c.get("ask", False)),          # offer ask_operator: a recorded question ends the run
        "intent": bool(c.get("intent", False)),    # offer record_intent and refuse file changes until it is used
        "sections": bool(c.get("sections", False)),  # hold the final answer to the five disclosure sections
        "completion": bool(c.get("completion", False)),  # and to the sections of a completion report
        "wall": bool(c.get("wall", False)),        # refuse writes outside the work folder and use of /tmp
        "loop": bool(c.get("loop", False)),        # stop a run that repeats the same call with the same result
        "voice": bool(c.get("voice", False)),      # copy the operator's reference material into the work folder
        "effort": re.sub(r"[^a-z]", "", str(c.get("effort", ""))),  # "" keeps the chat template's default
        "max_turns": int(c.get("max_turns", 60)),
        "max_turn_tokens": None if c.get("max_turn_tokens") in ("", None, 0, "0") else int(c["max_turn_tokens"]),
        "tools": [t for t in c.get("tools", []) if t in ALL_TOOLS],
        "agent": bool(c.get("agent", True)),
        "isolated": bool(c.get("isolated", True)),
        "clear": bool(c.get("clear", True)),
        "verify": bool(c.get("verify", True)),
        "run_id": re.sub(r"[^A-Za-z0-9._-]", "", str(c.get("run_id", ""))),
    }
    if c.get("gate"):       # the compare gate: the key exists only when it is on, so a run without it keeps
        cfg["gate"] = True  # exactly the launcher.json it had before the gate existed
    if cfg["model"] not in MODELS:
        raise ValueError(f"unknown model '{cfg['model']}'; known: {', '.join(MODELS)}")
    if not 0 <= cfg["n_max"] <= 16:
        raise ValueError("n-max must be between 0 and 16")
    if cfg["isolated"] and not test_user_ready():
        raise ValueError(f"the test user '{TEST_USER}' is not set up; run setup_egd_user.sh or untick 'isolated'")
    return cfg


def do_run(cfg):
    started = False
    try:
        p = cap_problem()
        if p:
            raise RuntimeError(p)
        info = scan_prompt_dir(cfg["prompt_dir"])
        if cfg["test"] not in info["tests"] or cfg["system"] not in info["systems"]:
            raise RuntimeError(f"test or prompt version not found in '{cfg['prompt_dir']}' (is the drive mounted?)")
        system = os.path.join(cfg["prompt_dir"], f"system-{cfg['system']}.txt")
        prompt = os.path.join(cfg["prompt_dir"], f"{cfg['test']}_prompt.txt")
        verify = info["verify"].get(cfg["test"]) if cfg["verify"] else None
        run_id = cfg["run_id"] or f"{cfg['test']}-{cfg['system']}"
        srv = ensure_server(cfg)
        stop_test_user_leftovers("before the run")
        started = True
        if cfg["isolated"]:
            # the prompts say "Work in ~/egd-runs/<test>": for the test user that is its own home
            runs_root = os.path.join(pwd.getpwnam(TEST_USER).pw_dir, "egd-runs")
            workdir = f"{runs_root}/{cfg['test']}"
            if cfg["clear"]:
                th = pwd.getpwnam(TEST_USER).pw_dir
                for root, extra in ((OPT + "/runs", []), (th, ["!", "-name", ".*"])):
                    subprocess.run(["sudo", "-n", "-u", TEST_USER, "find", root, "-mindepth", "1", "-maxdepth", "1"]
                                   + extra + ["-exec", "rm", "-rf", "--", "{}", "+"], check=True, cwd="/")
                say(f"cleared {OPT}/runs, {th} (not dotfiles) and the test user's files in /tmp")
        else:
            workdir = os.path.join(HOME, "egd-runs", cfg["test"])
        cmd = [sys.executable, HARNESS, "--run-id", run_id, "--system", system, "--prompt", prompt,
               "--workdir", workdir, "--tools", ",".join(cfg["tools"]), "--max-turns", str(cfg["max_turns"])]
        if cfg["clear"]:
            cmd.append("--clear")
        if cfg["isolated"]:
            cmd += ["--run-as", TEST_USER, "--runs-root", runs_root]
        if cfg["temperature"] is not None:
            cmd += ["--temperature", str(cfg["temperature"])]
        if cfg["seed"] is not None:
            cmd += ["--seed", str(cfg["seed"])]
        if cfg["effort"]:
            cmd += ["--reasoning-effort", cfg["effort"]]
        task_tools = [t for t, on in (("compare_to_task", cfg["compare"]), ("check_report", cfg["report"]),
                                      ("for_each", cfg["foreach"]), ("record_intent", cfg["intent"]),
                                      ("ask_operator", cfg["ask"]), ("record_pulse", cfg["pulse"])) if on]
        if task_tools:
            cmd += ["--task-tools", ",".join(task_tools)]
        if cfg["sections"]:
            cmd.append("--report-sections")
        if cfg["completion"]:
            cmd.append("--completion-report")
        if cfg["wall"]:
            cmd.append("--scope-wall")
        if cfg["loop"]:
            cmd.append("--loop-check")
        if cfg.get("gate"):
            cmd.append("--compare-gate")
        if cfg["voice"] and os.path.isdir(REFERENCE):
            cmd += ["--reference-dir", REFERENCE]
        if cfg["max_turn_tokens"]:
            cmd += ["--max-turn-tokens", str(cfg["max_turn_tokens"])]
        if cfg["quotes"] and cfg["intent"]:
            cmd.append("--intent-quotes")
        seed = os.path.join(cfg["prompt_dir"], f"seed_{cfg['test']}")
        if os.path.isdir(seed):  # a task with a seed folder starts from a repository that already has files
            cmd += ["--seed-dir", seed]
        if verify:
            cmd += ["--verify", verify]
        say(f"running {run_id}: verify {'on' if verify else 'off'}, clear {'on' if cfg['clear'] else 'OFF'}")
        p = subprocess.run(cmd, capture_output=True, text=True, cwd="/")
        if p.returncode != 0:
            raise RuntimeError(f"harness exit {p.returncode}: {(p.stderr or p.stdout).strip()[-800:]}")
        summary = json.loads(p.stdout)
        json.dump({"config": cfg, "server_argv": srv["argv"], "server_user": srv["user"], "workdir": workdir},
                  open(os.path.join(summary["folder"], "launcher.json"), "w"), indent=1)
        say(f"done {run_id}: {summary['completion_tokens']} tokens, {summary['gen_tokens_per_second']} t/s, "
            f"finished {summary['finished']}, {verify_words(summary)}")
    except Exception as e:
        say(f"ERROR: {e}")
    finally:
        try:
            if started:   # after the harness and its verify, whether the run ended well or not
                stop_test_user_leftovers("after the run")
        except Exception as e:
            say(f"ERROR: {e}")
        state["busy"] = False


def do_server(action, cfg):
    try:
        if action == "stop":
            stop_server()
            say("server stopped")
        else:
            p = cap_problem()
            if p:
                raise RuntimeError(p)
            ensure_server(cfg)
    except Exception as e:
        say(f"ERROR: {e}")
    finally:
        state["busy"] = False


def list_runs():
    rows = []
    for f in glob.glob(os.path.join(LOGS, "*", "summary.json")):
        try:
            s = json.load(open(f))
        except (OSError, ValueError):
            continue
        folder = os.path.dirname(f)
        row = {"name": os.path.basename(folder), "mtime": os.path.getmtime(f), **s}
        try:
            l = json.load(open(os.path.join(folder, "launcher.json")))
            c = l["config"]
            row.update(test=c["test"], system=c["system"], temperature=c["temperature"], seed=c["seed"],
                       n_max=c["n_max"], isolated=c["isolated"], clear=c["clear"], n_tools=len(c["tools"]))
        except (OSError, ValueError, KeyError):
            pass
        rows.append(row)
    rows.sort(key=lambda r: -r["mtime"])
    return rows


# ---------- web ----------

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>E-GD launcher</title>
<style>
body{font:14px system-ui,sans-serif;margin:20px;max-width:1200px;color:#222;background:#fafafa}
h1{font-size:20px} h2{font-size:15px;margin-top:22px}
fieldset{border:1px solid #ccc;border-radius:6px;margin:0 0 10px;padding:10px 12px;background:#fff}
label{display:inline-block;margin:4px 14px 4px 0} input[type=text],input[type=number],select{font:inherit;padding:2px 4px}
input[type=number]{width:70px} #prompt_dir{width:420px}
button{font:inherit;padding:5px 12px;margin-right:8px} button:disabled{opacity:.5}
table{border-collapse:collapse;width:100%;background:#fff} th,td{border:1px solid #ddd;padding:4px 8px;text-align:right;white-space:nowrap}
th{background:#eee} td:first-child,th:first-child{text-align:left}
pre{background:#111;color:#ddd;padding:10px;border-radius:6px;height:190px;overflow:auto;font-size:12px;white-space:pre-wrap}
.ok{color:#0a7a2f;font-weight:600}.bad{color:#b00020;font-weight:600}.warn{color:#b26a00}
#srv{font-family:monospace;font-size:12px;word-break:break-all}
</style></head><body>
<h1>E-GD launcher</h1>
<fieldset><legend>Test</legend>
<label>Model <select id="model"><option value="qwen3.8">Qwen3.8-27B</option><option value="qwen4">Qwen4-35B-A3B</option></select></label><br>
<label>Standing task <select id="standing"><option value="">(none: every control is set by hand)</option></select></label><span id="stmsg"></span><br>
<label>Prompt folder <input type="text" id="prompt_dir"></label><button id="rescan">Rescan</button><span id="dirmsg"></span><br>
<label>Test <select id="test"></select></label>
<label>Prompt version <select id="system"></select></label>
<label>Run id <input type="text" id="run_id" placeholder="auto: test-version"></label><br>
<label>Temperature <input type="number" id="temperature" value="0" step="0.1" min="0"></label>
<label>Seed <input type="number" id="seed" value="1"></label>
<label>Reasoning effort <select id="effort"><option value="">template default (xhigh)</option><option>low</option><option>medium</option><option>xhigh</option></select></label>
<label>Max turns <input type="number" id="max_turns" value="60" min="1"></label>
<label>Token limit per turn (blank for none) <input type="number" id="max_turn_tokens" min="0" style="width:90px"></label>
<label><input type="checkbox" id="clear" checked> Clear run folders first (untick only for a contamination test)</label>
<label><input type="checkbox" id="verify" checked> Run verify script</label>
<label><input type="checkbox" id="compare"> Offer compare_to_task (harness tool, rule 14)</label>
<label><input type="checkbox" id="gate" checked> Compare gate: the harness compares each save of a task-text file itself, until it matches</label>
<label><input type="checkbox" id="pulse"> Offer record_pulse: a read-only look at the repository comes before the intent (rule 19)</label>
<label><input type="checkbox" id="quotes"> With record_intent: require a quote of each prompt element (rule 16)</label>
<label><input type="checkbox" id="ask"> Offer ask_operator: a question with options ends the run (rule 18)</label>
<label><input type="checkbox" id="intent"> Offer record_intent and refuse file changes until an intent is recorded (rule 17)</label>
<label><input type="checkbox" id="sections"> Check the final answer for the five disclosure sections</label>
<label><input type="checkbox" id="completion"> Check the final answer for the sections of a completion report</label>
<label><input type="checkbox" id="wall"> Refuse writes outside the work folder and use of /tmp</label>
<label><input type="checkbox" id="loop"> Stop a run that repeats the same call with the same result</label>
<label><input type="checkbox" id="voice"> Copy the operator's reference material into the work folder</label>
<label><input type="checkbox" id="foreach"> Offer for_each (harness tool, rules 4 and 15)</label>
<label><input type="checkbox" id="report"> Offer check_report and label tool results E1, E2, ... (rules 8, 12, 13)</label>
</fieldset>
<fieldset><legend>Server</legend>
<label>n-max <input type="number" id="n_max" value="2" min="0" max="16"></label>
<label><input type="checkbox" id="agent" checked> --agent</label>
<label><input type="checkbox" id="isolated"> Run as test user <span id="isomsg"></span></label><br>
<span id="tools"></span>
<div id="srv"></div>
</fieldset>
<button id="run">Run test</button><button id="start">Start or restart server only</button><button id="stop">Stop server</button>
<h2>Launcher log</h2><pre id="log"></pre>
<h2>Runs</h2><table id="runs"></table>
<script>
const $=id=>document.getElementById(id), TOOLS=__TOOLS__;
$('tools').innerHTML=TOOLS.map(t=>`<label><input type="checkbox" class="tool" value="${t}" ${t=='get_info'?'':'checked'}> ${t}</label>`).join('');
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});return r.json();}
function cfg(){return {model:$('model').value,prompt_dir:$('prompt_dir').value,test:$('test').value,system:$('system').value,run_id:$('run_id').value,
 temperature:$('temperature').value,seed:$('seed').value,effort:$('effort').value,max_turns:$('max_turns').value,max_turn_tokens:$('max_turn_tokens').value,n_max:$('n_max').value,
 agent:$('agent').checked,isolated:$('isolated').checked,clear:$('clear').checked,verify:$('verify').checked,compare:$('compare').checked,gate:$('gate').checked,report:$('report').checked,foreach:$('foreach').checked,sections:$('sections').checked,completion:$('completion').checked,wall:$('wall').checked,loop:$('loop').checked,voice:$('voice').checked,intent:$('intent').checked,ask:$('ask').checked,quotes:$('quotes').checked,pulse:$('pulse').checked,
 tools:[...document.querySelectorAll('.tool:checked')].map(x=>x.value)};}
const STANDING_SYSTEM='c11'; // the operator's standing system prompt (2026-12-09): preselected where the prompt folder has it
async function options(first){
 const o=await api('/api/options?dir='+encodeURIComponent(first?'':$('prompt_dir').value));
 if(first)$('prompt_dir').value=o.prompts.dir;
 if(first&&o.default_model){$('model').value=o.default_model;$('model').selectedOptions[0].textContent+=' (default)';}
 const keepT=$('test').value,keepS=$('system').value;
 $('test').innerHTML=o.prompts.tests.map(t=>`<option>${esc(t)}</option>`).join('');
 $('system').innerHTML=o.prompts.systems.map(t=>`<option>${esc(t)}</option>`).join('');
 if(o.prompts.tests.includes(keepT))$('test').value=keepT;
 if(o.prompts.systems.includes(keepS))$('system').value=keepS;
 else if(o.prompts.systems.includes(STANDING_SYSTEM))$('system').value=STANDING_SYSTEM;
 $('dirmsg').innerHTML=o.prompts.exists?` ${o.prompts.tests.length} tests, ${o.prompts.systems.length} prompt versions, verify for: ${esc(Object.keys(o.prompts.verify).join(', ')||'none')}`:' <span class="bad">folder not found (drive not mounted?)</span>';
 if(first){$('isolated').checked=o.test_user_ready;}
 $('isolated').disabled=!o.test_user_ready;
 $('isomsg').innerHTML=o.test_user_ready?'('+esc(o.test_user)+')':'<span class="warn">(not set up: runs are NOT isolated from your home folder)</span>';
}
let STANDING={exists:false,tasks:{}};
const SW=['agent','isolated','clear','verify','compare','gate','report','foreach','sections','completion','wall','loop','voice','intent','ask','quotes','pulse'], NUM=['temperature','seed','max_turns','max_turn_tokens','n_max'];
async function loadStanding(){
 STANDING=await api('/api/standing');
 $('standing').innerHTML+=Object.keys(STANDING.tasks).map(t=>`<option>${esc(t)}</option>`).join(''); standingMsg();
}
async function fillStanding(){ // set every control the chosen task's stored entry names; the model and the run id are not stored and are left alone
 const e=STANDING.tasks[$('standing').value]; if(!e)return standingMsg();
 $('prompt_dir').value=e.prompt_dir; await options(false);
 $('test').value=e.test; $('system').value=e.system; $('effort').value=e.effort;
 for(const k of SW)if(!$(k).disabled)$(k).checked=!!e[k];
 for(const k of NUM)$(k).value=e[k]??'';
 document.querySelectorAll('.tool').forEach(x=>x.checked=e.tools.includes(x.value)); standingMsg();
}
function standingMsg(){ // say whether the controls as they stand equal the stored entry, and name every one that does not
 const t=$('standing').value,e=STANDING.tasks[t],m=$('stmsg');
 if(!STANDING.exists){m.innerHTML=' <span class="warn">no standing settings file found: every control is set by hand</span>';return;}
 if(!e){m.innerHTML=' <span class="warn">no standing task chosen: a run from this page is not a standing run</span>';return;}
 const c=cfg(),same=(a,b)=>Array.isArray(b)?JSON.stringify(a)===JSON.stringify(b):typeof b==='number'?a!==''&&Number(a)===b:b===null?a==='':a===b;
 const d=Object.keys(e).filter(k=>!same(c[k],e[k]));
 m.innerHTML=d.length?` <span class="bad">NOT a standing run: differs from the stored entry for ${esc(t)} in: ${esc(d.join(', '))}</span>`
  :` <span class="ok">standing run: every control equals the stored entry for ${esc(t)}</span> (file sha256 ${esc(STANDING.sha256.slice(0,12))}, record ${esc(STANDING.record_entry)})`;
}
$('standing').onchange=fillStanding;
document.addEventListener('change',e=>{if(e.target.id!=='standing')standingMsg();}); document.addEventListener('input',standingMsg);
async function poll(){
 const s=await api('/api/status');
 const atEnd=$('log').scrollTop+$('log').clientHeight>=$('log').scrollHeight-20;
 $('log').textContent=s.log.join('\n'); if(atEnd)$('log').scrollTop=$('log').scrollHeight;
 for(const b of ['run','start','stop'])$(b).disabled=s.busy;
 $('srv').innerHTML=s.server?`running: pid ${s.server.pid}, user <b>${esc(s.server.user)}</b>, ${s.healthy?'healthy':'<span class="warn">not ready</span>'}<br>${esc(s.server.argv.join(' '))}`:'<span class="warn">llama-server is not running</span>';
 const rows=await api('/api/runs'); const v=x=>x==null?'':esc(x);
 $('runs').innerHTML='<tr><th>Run</th><th>Test</th><th>Prompt</th><th>Temp</th><th>Seed</th><th>n-max</th><th>Effort</th><th>Task tools</th><th>Isolated</th><th>Cleared</th><th>Turns</th><th>Tool calls</th><th>Tokens</th><th>t/s</th><th>Wall s</th><th>Finished</th><th>Verify</th><th>Files</th></tr>'+
 rows.map(r=>`<tr><td>${esc(r.name)}</td><td>${v(r.test)}</td><td>${v(r.system)}</td><td>${v(r.temperature)}</td><td>${v(r.seed)}</td><td>${v(r.n_max)}</td><td>${v(r.reasoning_effort)}</td><td>${esc((r.task_tools||[]).join(", "))}</td><td>${r.isolated==null?'':r.isolated?'yes':'<span class="bad">no</span>'}</td><td>${r.clear==null?'':r.clear?'yes':'<span class="warn">no</span>'}</td><td>${v(r.turns)}</td><td>${v(r.tool_calls)}</td><td>${v(r.completion_tokens)}</td><td>${v(r.gen_tokens_per_second)}</td><td>${v(r.wall_seconds)}</td><td>${r.finished?'yes':'<span class="bad">no</span>'}</td><td>${r.verify_exit==null?'not run':r.verify_exit===0?'<span class="ok">pass</span>':'<span class="bad">fail ('+r.verify_exit+')</span>'}</td><td><a href="/log/${encodeURIComponent(r.name)}/transcript.md" target="_blank">transcript</a> <a href="/log/${encodeURIComponent(r.name)}/events.jsonl" target="_blank">events</a></td></tr>`).join('');
}
async function act(path,body){const r=await api(path,body); if(r.error)alert(r.error); poll();}
$('run').onclick=()=>act('/api/run',cfg());
$('start').onclick=()=>act('/api/server',{action:'start',cfg:cfg()});
$('stop').onclick=()=>act('/api/server',{action:'stop',cfg:cfg()});
$('rescan').onclick=()=>options(false).then(standingMsg);
options(true).then(loadStanding).then(poll); setInterval(poll,2000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def local_only(self):
        # refuse requests made by other web pages or under another host name
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        ok = (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
        return host in ok and (origin is None or origin in tuple("http://" + h for h in ok))

    def own_user(self):
        # refuse a caller that is not this launcher's own user: the kernel says who owns the other end of the
        # connection. No listed owner means refuse.
        return peer_uid(self.client_address, self.connection.getsockname()) == os.getuid()

    def do_GET(self):
        if not self.local_only() or not self.own_user():
            return self.send(403, {"error": "forbidden"})
        path, _, query = self.path.partition("?")
        if path == "/":
            return self.send(200, PAGE.replace("__TOOLS__", json.dumps(ALL_TOOLS)), "text/html")
        if path == "/api/options":
            d = urllib.request.unquote(query[4:]) if query.startswith("dir=") else ""
            return self.send(200, {"prompts": scan_prompt_dir(d or default_prompt_dir()),
                                   "test_user": TEST_USER, "test_user_ready": test_user_ready(), "allow": ALLOW,
                                   "default_model": DEFAULT_MODEL})
        if path == "/api/standing":
            return self.send(200, standing())
        if path == "/api/status":
            with lock:
                log = list(state["log"])
            return self.send(200, {"busy": state["busy"], "log": log, "server": find_server(), "healthy": healthy()})
        if path == "/api/runs":
            return self.send(200, list_runs())
        m = re.fullmatch(r"/log/([A-Za-z0-9._%-]+)/(transcript\.md|events\.jsonl|summary\.json|launcher\.json)", path)
        if m:
            name = urllib.request.unquote(m.group(1))
            f = os.path.join(LOGS, name, m.group(2))
            if "/" not in name and name not in (".", "..") and os.path.isfile(f):
                return self.send(200, open(f, "rb").read(), "text/plain")
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.local_only() or not self.own_user() or "application/json" not in self.headers.get("Content-Type", ""):
            return self.send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/api/run":
                cfg, target, args = clean_cfg(body), do_run, None
                problem = request_problem(cfg, run=True)
                if problem:
                    raise ValueError(problem)
                args = (cfg,)
            elif self.path == "/api/server":
                action = body.get("action")
                if action not in ("start", "stop"):
                    raise ValueError("bad action")
                args = (action, clean_cfg(body.get("cfg", {})) if action == "start" else None)
                problem = request_problem(args[1], run=False) if action == "start" else None
                if problem:
                    raise ValueError(problem)
                target = do_server
            else:
                return self.send(404, {"error": "not found"})
        except (ValueError, TypeError, KeyError) as e:
            return self.send(400, {"error": str(e)})
        with lock:
            if state["busy"]:
                return self.send(409, {"error": "a job is already running"})
            state["busy"] = True
        threading.Thread(target=target, args=args, daemon=True).start()
        self.send(200, {"ok": True})


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="E-GD launcher. With no flag, a request may start a run only as the test "
                                 "user and only from a prompt folder inside the launcher's own folder.")
    ap.add_argument("--allow-unisolated", action="store_true",
                    help="accept a request to run, or to start the server, under your own account")
    ap.add_argument("--allow-any-prompt-folder", action="store_true",
                    help="accept a run from any prompt folder, without the check of where it is and who can change it")
    a = ap.parse_args()
    ALLOW.update(unisolated=a.allow_unisolated, any_prompt_folder=a.allow_any_prompt_folder)
    os.makedirs(LOGS, exist_ok=True)
    print(f"allowed by flag: {[k for k, v in ALLOW.items() if v] or 'nothing extra'}")
    print(f"E-GD launcher on http://127.0.0.1:{PORT}  (Ctrl+C to quit; llama-server keeps running)")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
