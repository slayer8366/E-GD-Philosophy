"""Fake llama-server for testing egd_harness.py: same /tools and /v1/chat/completions shapes."""
import json, os, subprocess, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

def defn(name, props):
    return {"type": "function", "function": {"name": name, "description": name,
            "parameters": {"type": "object", "properties": props}}}

TOOLS = [
    {"tool": "exec_shell_command", "uses_cwd": True, "definition": defn("exec_shell_command", {"command": {"type": "string"}})},
    {"tool": "write_file", "uses_cwd": True, "definition": defn("write_file", {"path": {"type": "string"}, "content": {"type": "string"}})},
    {"tool": "read_file", "uses_cwd": True, "definition": defn("read_file", {"path": {"type": "string"}})},
    {"tool": "edit_file", "uses_cwd": True, "definition": defn("edit_file", {})},
    {"tool": "grep_search", "uses_cwd": True, "definition": defn("grep_search", {})},
    {"tool": "file_glob_search", "uses_cwd": True, "definition": defn("file_glob_search", {})},
    {"tool": "get_info", "uses_cwd": False, "definition": defn("get_info", {})},
]

SCRIPT = [  # one assistant message per turn
    {"reasoning_content": "Plan: write a file, then run it.", "content": "",
     "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "hello.py", "content": "print(6*7)\n"})}},
        {"id": "c2", "type": "function", "function": {"name": "get_info", "arguments": "{}"}}]},
    {"content": "", "tool_calls": [
        {"id": "c3", "type": "function", "function": {"name": "exec_shell_command", "arguments": json.dumps({"command": "python3 hello.py; pwd"})}}]},
    {"content": "Done. The script printed 42."},
]

if len(sys.argv) > 2:  # optional: a JSON file with the assistant messages to play, one per turn
    SCRIPT = json.load(open(sys.argv[2]))

class H(BaseHTTPRequestHandler):
    turn = 0
    def log_message(self, *a): pass
    def send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path == "/tools": self.send(200, TOOLS)
        elif self.path in ("/props", "/v1/models"): self.send(200, {"fake": True, "path": self.path})
        else: self.send(404, {"error": "nf"})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/tools":
            cwd = self.headers.get("x-tool-cwd"); p = body["params"]
            if body["tool"] == "write_file":
                open(os.path.join(cwd, p["path"]), "w").write(p["content"]); self.send(200, {"result": "written"})
            elif body["tool"] == "exec_shell_command":
                r = subprocess.run(p["command"], shell=True, cwd=cwd, capture_output=True, text=True)
                self.send(200, {"plain_text_response": r.stdout + r.stderr})
            elif body["tool"] == "read_file":
                fp = os.path.join(cwd, p["path"])
                self.send(200, {"plain_text_response": open(fp).read()} if os.path.isfile(fp) else {"error": "cannot stat file"})
            elif body["tool"] == "file_glob_search":
                import glob as _g
                self.send(200, {"plain_text_response": "\n".join(sorted(os.path.relpath(x, cwd) for x in _g.glob(os.path.join(cwd, p.get("pattern", "*")), recursive=True))) or "no matches"})
            else: self.send(404, {"error": "no"})
        elif self.path == "/v1/chat/completions":
            # check the harness sent back tool results correctly
            assert body["messages"][0]["role"] == "system"
            print("fake server got reasoning_effort =", body.get("reasoning_effort"), flush=True)
            if H.turn > 0: assert body["messages"][-1]["role"] in ("tool", "user"), body["messages"][-1]
            msg = dict(SCRIPT[H.turn]); msg["role"] = "assistant"; H.turn += 1
            finish = msg.pop("_finish_reason", "stop")  # a scripted turn may say it was cut off: "length"
            self.send(200, {"choices": [{"message": msg, "finish_reason": finish}],
                            "usage": {"completion_tokens": 100 * H.turn, "prompt_tokens": 500 + 50 * H.turn},
                            "timings": {"predicted_ms": 2500.0 * H.turn}})

HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
