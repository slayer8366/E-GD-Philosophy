#!/usr/bin/env python3
"""qwen_chat.py: desktop chat window for the local llama-server. No web browser needed.

  python3 ~/egd_harness/qwen_chat.py [--system FILE] [--cwd FOLDER]

Talks only to http://127.0.0.1:9931. Standard library plus the system's Python GTK 3.
The server runs under your own account here, so the tools can read and write your home folder.
Enter sends, Shift+Enter makes a new line.
"""
import argparse, glob, json, os, subprocess, sys, threading, urllib.request, urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import egd_launcher as launcher

URL = launcher.SERVER_URL
BASE_CFG = {"isolated": False, "agent": True, "tools": []}
# Working-session draft length (--spec-draft-n-max) per model. These values belong to this window only: they must
# never be copied into the launcher's default or a launcher.json, where a test run could pick them up (tests use 2).
# The list of models and each model's command come from the launcher's MODELS registry, so a model added there shows
# up here without a change to this file; until it gets a line below it starts at NEW_MODEL_N_MAX.
CHAT_N_MAX = {"qwen3.8": 3, "qwen4": 3}
NEW_MODEL_N_MAX = 2
LAUNCHER_STATUS = "http://127.0.0.1:9950/api/status"
CAP_FILES = "/sys/class/drm/card*/device/hwmon/hwmon*/power1_cap"
CAP_WANT = 250000000
WINDOW = None   # the open window, for a test script
DECLINED = "The user declined this tool call."


def post_json(path, body, headers=None, timeout=3600):
    req = urllib.request.Request(URL + path, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    return urllib.request.urlopen(req, timeout=timeout)


def model_names():
    return list(launcher.MODELS)


def chat_n_max(model):
    return CHAT_N_MAX.get(model, NEW_MODEL_N_MAX)


def chat_cfg(model, n_max):
    """The server request this window makes. It always names the model itself; the launcher has no default for it."""
    if model not in launcher.MODELS:
        raise ValueError(f"unknown model {model!r}; the launcher lists {model_names()}")
    return dict(BASE_CFG, model=model, n_max=int(n_max))


def model_of(server):
    """Name of the model a running server was started with, or None if it is not one the launcher lists."""
    argv = (server or {}).get("argv") or []
    path = argv[argv.index("-m") + 1] if "-m" in argv[:-1] else ""
    for name, m in launcher.MODELS.items():
        if os.path.basename(path) == os.path.basename(m["model"]):
            return name
    return None


def blocker(loading):
    """A reason this window must not touch the server now, or None. Never pull the server out from under a test run;
    never load a model unless the GPU power cap reads 250 W."""
    try:
        with urllib.request.urlopen(LAUNCHER_STATUS, timeout=3) as r:
            if json.load(r).get("busy"):
                return "the launcher is running a job (a test run or a server change). Try again when it is idle."
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ConnectionRefusedError):
            return f"could not ask the launcher whether it is busy ({e.reason})."
    except Exception as e:
        return f"could not ask the launcher whether it is busy ({e})."
    if subprocess.run(["pgrep", "-f", r"egd_harness\.py"], capture_output=True).returncode == 0:
        return "a harness run is in progress."
    if loading:
        try:
            caps = [int(open(f).read()) for f in sorted(glob.glob(CAP_FILES))]
        except (OSError, ValueError) as e:
            return f"could not read the GPU power cap ({e})."
        if caps != [CAP_WANT]:
            return f"the GPU power cap reads {caps}, not [{CAP_WANT}] (250 W). Set it with: sudo amd-smi set -o 250 ppt0"
    return None


class Engine:
    """The chat and tool loop. No GTK in here; `ui` receives callbacks from the worker thread."""

    def __init__(self, ui):
        self.ui = ui
        self.messages = []
        self.cancel = threading.Event()
        self.resp = None

    def reset(self):
        self.messages = []

    def stop(self):
        self.cancel.set()
        try:
            if self.resp:
                self.resp.close()
        except Exception:
            pass

    def tool_defs(self):
        with urllib.request.urlopen(URL + "/tools", timeout=10) as r:
            return json.loads(r.read().decode())

    def stream_turn(self, defs):
        """One completion. Returns (content, reasoning, tool_calls, timings)."""
        body = {"messages": self.messages, "stream": True}
        if defs:
            body["tools"] = [d["definition"] for d in defs]
        content, reasoning, calls, timings = "", "", {}, {}
        self.resp = post_json("/v1/chat/completions", body)
        with self.resp as r:
            for raw in r:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if chunk.get("timings"):
                    timings = chunk["timings"]
                if chunk.get("error"):
                    raise RuntimeError(json.dumps(chunk["error"]))
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("reasoning_content"):
                        reasoning += d["reasoning_content"]
                        self.ui.delta("reasoning", d["reasoning_content"])
                    if d.get("content"):
                        content += d["content"]
                        self.ui.delta("content", d["content"])
                    for tc in d.get("tool_calls") or []:
                        c = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function",
                                                                  "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            c["id"] = tc["id"]
                        f = tc.get("function") or {}
                        if f.get("name"):
                            c["function"]["name"] += f["name"]
                        if f.get("arguments"):
                            c["function"]["arguments"] += f["arguments"]
        return content, reasoning, [calls[i] for i in sorted(calls)], timings

    def run_tool(self, call, by_name, cwd, ask):
        name = call["function"]["name"]
        try:
            params = json.loads(call["function"]["arguments"] or "{}")
        except ValueError:
            return f"error: arguments were not valid JSON: {call['function']['arguments'][:200]}"
        d = by_name.get(name)
        if d is None:
            return f"error: tool '{name}' is not available"
        self.ui.tool_call(name, params)
        writes = (d.get("permissions") or {}).get("write") or name == "exec_shell_command"
        if ask and writes and not self.ui.confirm(name, params):
            return DECLINED
        try:
            with post_json("/tools", {"tool": name, "params": params}, {"x-tool-cwd": cwd}) as r:
                result = json.loads(r.read().decode() or "null")
        except urllib.error.HTTPError as e:
            return f"error: tool server returned {e.code}: {e.read().decode(errors='replace')[:500]}"
        if isinstance(result, dict) and isinstance(result.get("plain_text_response"), str):
            return result["plain_text_response"]
        return result if isinstance(result, str) else json.dumps(result)

    def send(self, text, system, use_tools, cwd, ask, max_turns=60):
        """Run in a worker thread."""
        self.cancel.clear()
        try:
            if not self.messages and system:
                self.messages.append({"role": "system", "content": system})
            self.messages.append({"role": "user", "content": text})
            defs = self.tool_defs() if use_tools else []
            by_name = {d["definition"]["function"]["name"]: d for d in defs}
            tokens, ms = 0, 0.0
            for _ in range(max_turns):
                self.ui.turn_start()
                content, reasoning, calls, t = self.stream_turn(defs)
                tokens += t.get("predicted_n", 0)
                ms += t.get("predicted_ms", 0.0)
                out = {"role": "assistant", "content": content}
                if reasoning:
                    out["reasoning_content"] = reasoning
                if calls:
                    out["tool_calls"] = calls
                self.messages.append(out)
                if not calls:
                    break
                for c in calls:
                    result = DECLINED if self.cancel.is_set() else self.run_tool(c, by_name, cwd, ask)
                    self.ui.tool_result(c["function"]["name"], result)
                    self.messages.append({"role": "tool", "tool_call_id": c["id"] or c["function"]["name"],
                                          "content": result})
                if self.cancel.is_set():
                    break
            else:
                self.ui.error(f"stopped after {max_turns} turns")
            self.ui.done(tokens, (tokens / (ms / 1000.0)) if ms else 0.0, self.cancel.is_set())
        except Exception as e:
            if self.cancel.is_set():
                self.ui.done(0, 0.0, True)
            else:
                self.ui.error(f"{type(e).__name__}: {e}")
                self.ui.done(0, 0.0, False)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--system", default=None, help="file with a system prompt")
    ap.add_argument("--cwd", default=os.path.expanduser("~/qwen-work"), help="folder the tools work in")
    a = ap.parse_args()

    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, Gdk, GLib, Pango

    class Win(Gtk.Window):
        def __init__(self):
            super().__init__(title="Qwen chat")
            self.set_default_size(980, 760)
            self.engine = Engine(self)
            self.busy = False
            self.in_reasoning = False
            self.in_content = False

            hb = Gtk.HeaderBar(title="Qwen chat", show_close_button=True)
            self.set_titlebar(hb)
            new = Gtk.Button(label="New chat")
            new.connect("clicked", self.on_new)
            hb.pack_start(new)
            self.srv_btn = Gtk.Button(label="Start server")
            self.srv_btn.connect("clicked", self.on_server)
            hb.pack_end(self.srv_btn)
            self.nmax_btn = Gtk.Button(label="Apply")
            self.nmax_btn.set_tooltip_text("Restart the server with this model and n-max")
            self.nmax_btn.connect("clicked", self.on_nmax)
            self.nmax_btn.set_sensitive(False)
            hb.pack_end(self.nmax_btn)
            self.nmax_spin = Gtk.SpinButton.new_with_range(0, 16, 1)
            self.model_box = Gtk.ComboBoxText()
            for name in model_names():
                self.model_box.append(name, name)
            self.model_box.set_active(0)
            self.model_box.set_tooltip_text("Model the server is started with. Apply reloads the server with it.")
            self.model_synced = False
            self.nmax_spin.set_value(chat_n_max(self.model_box.get_active_id()))
            self.nmax_spin.set_tooltip_text("--spec-draft-n-max for the server this window starts")
            self.nmax_spin.connect("value-changed", lambda *_: self._server_state(getattr(self, "server", None),
                                                                                  getattr(self, "server_ok", False)))
            hb.pack_end(self.nmax_spin)
            hb.pack_end(Gtk.Label(label="n-max"))
            self.model_box.connect("changed", self.on_model)
            hb.pack_end(self.model_box)
            self.srv_lbl = Gtk.Label(label="checking server...")
            hb.pack_end(self.srv_lbl)

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=8)
            self.add(box)

            opts = Gtk.Box(spacing=10)
            box.pack_start(opts, False, False, 0)
            self.tools_chk = Gtk.CheckButton(label="Tools", active=True)
            self.ask_chk = Gtk.CheckButton(label="Ask before shell and write tools", active=True)
            self.reason_chk = Gtk.CheckButton(label="Show reasoning", active=True)
            os.makedirs(a.cwd, exist_ok=True)
            self.cwd_btn = Gtk.FileChooserButton(title="Folder the tools work in",
                                                 action=Gtk.FileChooserAction.SELECT_FOLDER)
            self.cwd_btn.set_filename(a.cwd)
            self.sys_btn = Gtk.FileChooserButton(title="System prompt file", action=Gtk.FileChooserAction.OPEN)
            if a.system:
                self.sys_btn.set_filename(os.path.abspath(os.path.expanduser(a.system)))
            sys_clear = Gtk.Button(label="No prompt")
            sys_clear.connect("clicked", lambda *_: self.sys_btn.unselect_all())
            for w in (self.tools_chk, Gtk.Label(label="in"), self.cwd_btn, self.ask_chk, self.reason_chk,
                      Gtk.Label(label="System prompt:"), self.sys_btn, sys_clear):
                opts.pack_start(w, False, False, 0)

            self.view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                     left_margin=10, right_margin=10, top_margin=8, bottom_margin=8)
            self.buf = self.view.get_buffer()
            self.buf.create_tag("user", weight=Pango.Weight.BOLD, foreground="#1a5fb4")
            self.buf.create_tag("head", weight=Pango.Weight.BOLD)
            self.buf.create_tag("reasoning", style=Pango.Style.ITALIC, foreground="#77767b")
            self.buf.create_tag("tool", family="monospace", scale=0.9, foreground="#26a269")
            self.buf.create_tag("result", family="monospace", scale=0.85, foreground="#5e5c64")
            self.buf.create_tag("error", foreground="#c01c28", weight=Pango.Weight.BOLD)
            self.buf.create_tag("note", scale=0.85, foreground="#77767b")
            self.end = self.buf.create_mark("end", self.buf.get_end_iter(), False)
            self.scroll = Gtk.ScrolledWindow()
            self.scroll.add(self.view)
            box.pack_start(self.scroll, True, True, 0)

            row = Gtk.Box(spacing=6)
            box.pack_start(row, False, False, 0)
            self.input = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=6, right_margin=6,
                                      top_margin=6, bottom_margin=6)
            self.input.connect("key-press-event", self.on_key)
            isw = Gtk.ScrolledWindow(min_content_height=84)
            isw.add(self.input)
            row.pack_start(Gtk.Frame(child=isw), True, True, 0)
            self.send_btn = Gtk.Button(label="Send")
            self.send_btn.connect("clicked", self.on_send)
            row.pack_start(self.send_btn, False, False, 0)

            self.status = Gtk.Label(label="", xalign=0)
            box.pack_start(self.status, False, False, 0)

            self.connect("destroy", self.on_quit)
            GLib.timeout_add_seconds(3, self.poll_server)
            self.poll_server()
            self.input.grab_focus()

        # ----- transcript -----
        def put(self, text, tag=None):
            v = self.scroll.get_vadjustment()
            at_end = v.get_value() + v.get_page_size() >= v.get_upper() - 40
            it = self.buf.get_end_iter()
            if tag:
                self.buf.insert_with_tags_by_name(it, text, tag)
            else:
                self.buf.insert(it, text)
            if at_end:
                self.view.scroll_to_mark(self.end, 0.0, False, 0, 1.0)

        def newline_if_needed(self):
            it = self.buf.get_end_iter()
            if it.get_offset() == 0:
                return
            prev = it.copy()
            prev.backward_char()
            if self.buf.get_text(prev, it, True) != "\n":
                self.put("\n")

        # ----- engine callbacks (worker thread) -----
        def turn_start(self):
            GLib.idle_add(self._turn_start)

        def _turn_start(self):
            self.in_reasoning = False
            self.in_content = False

        def delta(self, kind, text):
            GLib.idle_add(self._delta, kind, text)

        def _delta(self, kind, text):
            if kind == "reasoning":
                if not self.reason_chk.get_active():
                    return
                if not self.in_reasoning:
                    self.newline_if_needed()
                    self.in_reasoning = True
                self.put(text, "reasoning")
            else:
                if not self.in_content:
                    self.newline_if_needed()
                    self.put("\nQwen\n", "head")
                    self.in_content = True
                self.put(text)

        def tool_call(self, name, params):
            GLib.idle_add(self._block, f"\n> {name} {json.dumps(params, ensure_ascii=False)[:600]}\n", "tool")

        def tool_result(self, name, text):
            shown = text if len(text) <= 3000 else text[:3000] + f"\n... ({len(text) - 3000} more characters)"
            GLib.idle_add(self._block, shown.rstrip("\n") + "\n", "result")

        def _block(self, text, tag):
            self.newline_if_needed()
            self.put(text, tag)

        def error(self, msg):
            GLib.idle_add(self._block, "Error: " + msg + "\n", "error")

        def done(self, tokens, tps, cancelled):
            GLib.idle_add(self._done, tokens, tps, cancelled)

        def _done(self, tokens, tps, cancelled):
            self.busy = False
            self.send_btn.set_label("Send")
            self.newline_if_needed()
            if cancelled:
                self.put("(stopped)\n", "note")
            self.status.set_text(f"{tokens} tokens, {tps:.1f} t/s" if tokens else "")
            self.input.grab_focus()

        def confirm(self, name, params):
            ev, answer = threading.Event(), []

            def ask():
                d = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                      buttons=Gtk.ButtonsType.NONE, text=f"Allow Qwen to run {name}?")
                shown = params.get("command") if name == "exec_shell_command" else json.dumps(params, indent=1)
                d.format_secondary_text(str(shown)[:1500])
                d.add_buttons("Decline", Gtk.ResponseType.NO, "Allow", Gtk.ResponseType.YES)
                answer.append(d.run() == Gtk.ResponseType.YES)
                d.destroy()
                ev.set()

            GLib.idle_add(ask)
            ev.wait()
            return answer[0]

        # ----- actions -----
        def on_key(self, w, e):
            if e.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not e.state & Gdk.ModifierType.SHIFT_MASK:
                self.on_send()
                return True
            return False

        def on_send(self, *_):
            if self.busy:
                self.engine.stop()
                return
            ib = self.input.get_buffer()
            text = ib.get_text(ib.get_start_iter(), ib.get_end_iter(), True).strip()
            if not text:
                return
            system = None
            f = self.sys_btn.get_filename()
            if f and not self.engine.messages:
                try:
                    system = open(f).read()
                except OSError as e:
                    return self._block(f"Error: cannot read the system prompt: {e}\n", "error")
                self._block(f"(system prompt: {f})\n", "note")
            cwd = self.cwd_btn.get_filename() or a.cwd
            srv = getattr(self, "server", None)
            if not srv:
                return self._block("Error: the server is not running. Press Start server.\n", "error")
            me = launcher.pwd.getpwuid(os.getuid()).pw_name
            if self.tools_chk.get_active() and srv["user"] != me and cwd.startswith(launcher.HOME + os.sep):
                self._block(f"Note: the server runs as {srv['user']} (test setup), which cannot enter {cwd}. "
                            "Tools will fail there. Press Stop server, then Start server, to run it under your account.\n",
                            "error")
            ib.set_text("")
            self.newline_if_needed()
            self.put("\nYou\n", "user")
            self.put(text + "\n")
            self.view.scroll_to_mark(self.end, 0.0, False, 0, 1.0)
            self.busy = True
            self.in_content = False
            self.send_btn.set_label("Stop")
            self.status.set_text("generating...")
            threading.Thread(target=self.engine.send, daemon=True,
                             args=(text, system, self.tools_chk.get_active(), cwd, self.ask_chk.get_active())).start()

        def on_new(self, *_):
            if self.busy:
                return
            self.engine.reset()
            self.buf.set_text("")
            self.status.set_text("")

        def poll_server(self):
            def work():
                s = launcher.find_server()
                ok = launcher.healthy() if s else False
                GLib.idle_add(self._server_state, s, ok)
            threading.Thread(target=work, daemon=True).start()
            return True

        def _server_state(self, s, ok):
            self.server = s
            self.server_ok = ok
            running = s["argv"][s["argv"].index("--spec-draft-n-max") + 1] if s and "--spec-draft-n-max" in s["argv"] else None
            running_model = model_of(s)
            if s and running_model and not self.model_synced:
                # first sight of a running server: show its model, with this window's n-max for that model
                self.model_synced = True
                self.model_box.set_active_id(running_model)
            # Apply only when a server is running with a different model or n-max and nothing is in progress
            differs = running != str(self.nmax_spin.get_value_as_int()) or running_model != self.model_box.get_active_id()
            self.nmax_btn.set_sensitive(bool(s) and differs and not self.busy and not getattr(self, "srv_busy", False))
            if not s:
                self.srv_lbl.set_text("server: not running")
                self.srv_btn.set_label("Start server")
            else:
                nmax = s["argv"][s["argv"].index("--spec-draft-n-max") + 1] if "--spec-draft-n-max" in s["argv"] else "?"
                self.srv_lbl.set_text(f"server: {'ready' if ok else 'loading'}, {running_model or 'unlisted model'}, "
                                      f"user {s['user']}, n-max {nmax}")
                self.srv_btn.set_label("Stop server")
            self.srv_btn.set_sensitive(not getattr(self, "srv_busy", False))

        def on_model(self, *_):
            self.nmax_spin.set_value(chat_n_max(self.model_box.get_active_id()))
            self._server_state(getattr(self, "server", None), getattr(self, "server_ok", False))

        def on_server(self, *_):
            if self.busy or getattr(self, "srv_busy", False):
                return
            starting = not getattr(self, "server", None)
            why = blocker(loading=starting)
            if why:
                return self._block(f"Refused: {why}\n", "error")
            self.srv_busy = True
            self.srv_btn.set_sensitive(False)
            model, n = self.model_box.get_active_id(), self.nmax_spin.get_value_as_int()
            self.srv_lbl.set_text(f"server: starting {model}..." if starting else "server: stopping...")

            def work():
                try:
                    if starting:
                        launcher.ensure_server(chat_cfg(model, n))
                    else:
                        launcher.stop_server()
                except Exception as e:
                    self.error(str(e))
                self.srv_busy = False
                self.poll_server()
            threading.Thread(target=work, daemon=True).start()

        def on_nmax(self, *_):
            """Reload the server with the model and n-max chosen in the header: one stop and one start."""
            if self.busy or getattr(self, "srv_busy", False) or not getattr(self, "server", None):
                return
            why = blocker(loading=True)
            if why:
                return self._block(f"Refused: {why}\n", "error")
            model, n = self.model_box.get_active_id(), self.nmax_spin.get_value_as_int()
            self.srv_busy = True
            self.srv_btn.set_sensitive(False)
            self.nmax_btn.set_sensitive(False)
            self.srv_lbl.set_text(f"server: reloading {model} with n-max {n}...")

            def work():
                try:
                    launcher.ensure_server(chat_cfg(model, n))
                except Exception as e:
                    self.error(str(e))
                self.srv_busy = False
                self.poll_server()
            threading.Thread(target=work, daemon=True).start()

        def on_quit(self, *_):
            self.engine.stop()
            Gtk.main_quit()

    global WINDOW
    w = WINDOW = Win()
    w.show_all()
    if os.environ.get("QWEN_CHAT_SELFTEST"):
        GLib.timeout_add_seconds(int(os.environ["QWEN_CHAT_SELFTEST"]), Gtk.main_quit)
    Gtk.main()


if __name__ == "__main__":
    main()
