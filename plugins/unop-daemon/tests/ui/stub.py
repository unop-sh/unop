"""A stub of the daemon API for the UI. Run: python stub.py [port]. The token is 'test'. Nothing is real."""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from unop_daemon.server import HEADERS, UI
from unop_ui.assets import PLUGINS, Assets, Panel

HERE = Path(__file__).parent
ASSETS = Assets(UI, ui_dir=str(HERE / "theme"), panels={"demo": Panel(title="Demo", dir=str(HERE / "panel"))})
EVIL = '<img src=x onerror="window.pwned=1">'
events: list = []
posts: list = []
halted: list = []
made: list = []


def request(op, target, **args):
    return {"connection": "tickets", "op": op, "target": target, "args": args, "secret_ref": "env://TOKEN"}


def call(id, state, op, target, undo=None, decision=None, **args):
    return {"call_id": id, "state": state, "risk": "read" if op == "GET" else "mutate", "request": request(op, target, **args), "undo": undo, "decision": decision}


def run(id, workflow, state, steps=(), approvals=(), output=None, error=None):
    return {"run_id": id, "workflow": workflow, "state": state, "output": output, "error": error, "created_at": time.time(),
            "code_digest": "c" * 64, "manifest_digest": "d" * 64, "control": "none", "steps": list(steps), "approvals": list(approvals)}


def step(name, state, calls=(), error=None, cached=False):
    return {"step": name, "state": state, "attempt": 1, "error": error, "calls": list(calls), "cached": cached, "duration_s": None if cached else 1.5}


GATES = {"rule": "2 approvals from different persons or systems are necessary, from these 2: terminal; terminal", "progress": ["quorum 2/2: 1 of 2 distinct principals approved: alice"],
         "votes": [{"gate": "terminal", "granted": True, "principal": "alice", "evidence": EVIL}], "open": ["terminal#2"], "result": None}


def approval(id, undo, op, target, **args):
    return {"says": f"Send data to the web service {EVIL}", "gates": GATES if op == "POST" else None} | {"approval_id": id, "step": "create", "request": request(op, target, **args), "undo": undo, "expires_at": time.time() + 86400}


API = "https://tickets.example.com/v1/tickets"
METRICS = """# HELP unop_runs_total Runs
# TYPE unop_runs_total counter
unop_runs_total{workspace="default",workflow="say \\"hi\\"",state="RUNNING"} 7
unop_runs_total{workspace="default",workflow="say \\"hi\\"",state="SUCCEEDED"} 3
unop_runs_total{workspace="default",workflow="say \\"hi\\"",state="FAILED"} 1
unop_runs_total{workspace="other",workflow="hidden",state="SUCCEEDED"} 40
unop_step_failures_total{workspace="default",workflow="a",step="send"} 2
unop_run_exec_ms_bucket{workspace="default",workflow="a",le="100"} 1
unop_run_exec_ms_bucket{workspace="default",workflow="a",le="1000"} 3
unop_run_exec_ms_bucket{workspace="default",workflow="a",le="+Inf"} 4
unop_run_exec_ms_sum{workspace="default",workflow="a"} 8000
unop_run_exec_ms_count{workspace="default",workflow="a"} 4
"""
runs = [
    run("r-wait", "ticket-triage", "WAITING_APPROVAL", [step("read", "SUCCEEDED", [call("c1", "APPLIED", "GET", API)]),
        step("create", "SUSPENDED", [call("c2", "WAITING_APPROVAL", "POST", API, "close_ticket", title=EVIL)])],
        [approval("ap-1", "close_ticket", "POST", API, title=EVIL, note="safe\u202etxt.exe"), approval("ap-2", None, "DELETE", API + "/7")]),
    run("r-live", EVIL, "RUNNING", [step("watch", "RUNNING")]),
    run("r-done", "backup-check", "SUCCEEDED", [step("read", "SUCCEEDED", cached=True), step("make", "SUCCEEDED", [
        call("c0", "APPLIED", "RUN", "model:small") | {"agent": True, "tokens": 1200}, call("c3", "APPLIED", "POST", API, "close_ticket", "APPROVED"),
        call("c4", "APPLIED", "DELETE", API + "/9"), call("c5", "DENIED", "POST", API + "/blocked")])], output={"text": EVIL}),
    run("r-bad", "disk-cleanup", "NEEDS_OPERATOR", [step("clean", "FAILED_DIRTY", error="CallUnknown: " + EVIL)]),
]


def log(id, type):
    events.append({"seq": len(events) + 1, "run_id": id, "type": type, "payload": {}, "at": time.time()})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): ...

    def reply(self, status, body, type="application/json", cookie=False):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {**HEADERS, "Content-Type": type}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", "stub=1; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/login/options":
            return self.reply(200, {"sso": True})
        name = {"/": "index.html", "/login": "login.html"}.get(url.path, url.path[1:])
        if not name.startswith(("api/", "posts", "metrics")):
            try:
                file = ASSETS.read_panel(name.removeprefix(PLUGINS)) if name.startswith(PLUGINS) else ASSETS.read(name)
            except LookupError:
                return self.reply(404, {"error": "no such address"})
            return self.reply(200, file.data, file.type)
        if url.path == "/posts":
            return self.reply(200, posts)
        if "stub=1" not in self.headers.get("Cookie", ""):
            return self.reply(401, {"error": "sign in"})
        if url.path == "/api/workspaces":
            return self.reply(200, [{"name": "default", "default": True, "halted": False}, {"name": "lab", "default": False, "halted": False}])
        self.path = self.path.replace("/api/workspaces/lab/", "/api/")
        url = urlsplit(self.path)
        if url.path == "/api/ui":
            return self.reply(200, {"panels": ASSETS.describe()})
        if url.path.endswith("/events") and url.path.startswith("/api/runs/"):
            return self.reply(200, [{"seq": 1, "run_id": "r-done", "type": "run.SUCCEEDED", "payload": {}, "at": time.time()}])
        if url.path == "/metrics":
            return self.reply(200, METRICS.encode(), "text/plain; version=0.0.4; charset=utf-8")
        if url.path == "/api/connections":
            return self.reply(200, {"connections": [{"name": "tickets", "type": "http", "base_url": API, "secret_ref": "env://TOKEN", "pack": "packs/desk.toml", "methods": ["GET", "POST"], "workflows": [f"{EVIL}/workflow.py"]}],
                                    "packs": [{"ref": "packs/desk.toml", "digest": "e" * 64, "connections": ["tickets"], "workflows": ["ticket-triage/workflow.py"]}]})
        if url.path == "/api/audit":
            return self.reply(200, [{"seq": 9, "at": time.time(), "run_id": "r-done", "workflow": "backup-check", "type": "approval.GRANTED", "actor": EVIL, "detail": "terminal"}])
        if url.path == "/api/templates":
            return self.reply(200, [{"name": "minimal", "summary": "One step."}, {"name": "mail-intake", "summary": EVIL}])
        if url.path == "/api/workflows":
            return self.reply(200, [{"name": n, "path": f"{n}/workflow.py", "steps": ["read", "create"]} for n in ("ticket-triage", "new one", *made)])
        if url.path == "/api/workflows/plan":
            return self.reply(200, {"workflow": "ticket-triage", "steps": ["read", "create"], "tools": [], "problems": [], "hooks": [], "plugins": [], "subflows": {}, "summary": [{"title": "It can change", "lines": ["Nothing. " + EVIL]}], "requests": [
                {"in": "read", "op": "GET", "target": API, "gate": "allow", "undo": None, "irreversible": False},
                {"in": "create", "op": "POST", "target": API, "gate": "ask", "undo": "close_ticket", "irreversible": False}]})
        if url.path == "/api/runs":
            return self.reply(200, [{k: r[k] for k in ("run_id", "workflow", "state", "created_at")} for r in runs])
        if url.path == "/api/events":
            return self.stream(int(parse_qs(url.query).get("after", [len(events)])[0]))
        if url.path == "/api/status":
            return self.reply(200, {"halted": bool(halted)})
        if url.path == "/api/approvals":
            return self.reply(200, [a | {"run_id": r["run_id"], "workflow": r["workflow"]} for r in runs for a in r["approvals"]])
        found = next((r for r in runs if url.path == f"/api/runs/{r['run_id']}"), None)
        self.reply(200, found) if found else self.reply(404, {"error": "no such run"})

    def stream(self, seq):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            while True:
                for event in events[seq:]:
                    self.wfile.write(f"event: journal\ndata: {json.dumps(event)}\n\n".encode())
                    seq = event["seq"]
                self.wfile.write(b": alive\n\n")
                self.wfile.flush()
                time.sleep(0.2)
        except OSError:
            return

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
        parts = self.path.strip("/").split("/")
        if self.path == "/login":
            return self.reply(200, {}, cookie=True) if body.get("token") == "test" else self.reply(401, {"error": "wrong token"})
        posts.append([self.path, body])
        if self.path == "/api/runs":
            if body["path"].startswith("new one"):
                return self.reply(202, {"run_id": None, "state": "NOT_ACCEPTED", "command": "unop check x --accept", "directory": "/w"})
            runs.insert(0, run(f"r-new{len(runs)}", "ticket-triage", "RUNNING"))
            log(runs[0]["run_id"], "run.RUNNING")
            return self.reply(202, {"run_id": runs[0]["run_id"], "state": "RUNNING"})
        if self.path == "/api/workflows":
            made.append(body["name"])
            return self.reply(201, {"path": f"{body['name']}/workflow.py", "message": "created"})
        if parts[1] == "approvals":
            for r in runs:
                r["approvals"] = [a for a in r["approvals"] if a["approval_id"] != parts[2]]
            log("r-wait", "approval.GRANTED")
        elif parts[1] == "rearm":
            halted.clear()
        elif parts[1] == "kill-all":
            halted.append(1)
            for r in runs:
                r["state"] = "FAILED" if r["state"] in ("RUNNING", "WAITING_APPROVAL") else r["state"]
            log("", "control.kill")
        elif parts[1] == "runs":
            r = next(r for r in runs if r["run_id"] == parts[2])
            if parts[3] == "replay":
                return self.reply(200, {"run_id": r["run_id"], "result": "HIT", "component": None})
            if parts[3] == "steer":
                r["steers"] = [*r.get("steers", []), {"message": body["message"], "state": "WAITING", "created_at": 0}]
                log(r["run_id"], "run.steer")
                return self.reply(202, {"run_id": r["run_id"]})
            r["state"] = {"rollback": "ROLLED_BACK", "pause": "PAUSED", "resume": "RUNNING", "kill": "FAILED"}.get(parts[3], r["state"])
            log(r["run_id"], "run." + r["state"])
            return self.reply(200, {"run_id": r["run_id"], "state": r["state"]})
        self.reply(200, {})


if __name__ == "__main__":
    ThreadingHTTPServer.request_queue_size = 128
    server = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8791), Handler)
    server.daemon_threads = True
    print(server.server_port, flush=True)
    server.serve_forever()
