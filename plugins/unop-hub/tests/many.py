"""Many small stand-ins of unop-daemon in one process, and a shop that a real workflow calls. test_fleet_page.py starts it.

It prints one JSON line: {"nodes": [port, ...], "shop": port}. Each stand-in answers only the reads that a hub does.
"""

import json
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

FLOWS = ("backup-check", "ticket-triage", "certificate-renewal", "disk-cleanup", "invoice-match")
START = time.time()


class Handler(BaseHTTPRequestHandler):
    def reply(self, value: Any, status: int = 200) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: Any) -> None: ...


def stand_in(number: int) -> type[Handler]:
    """Each number gives the same server again: most are quiet, some work, wait, stop, or do not answer."""
    dice = random.Random(number)
    kind = {3: "WAITING_APPROVAL", 5: "RUNNING", 8: "NEEDS_OPERATOR", 11: "halted", 13: "lost"}.get(number % 17, "SUCCEEDED")
    flow = dice.choice(FLOWS)
    runs = [{"run_id": f"r{number:03}{index}", "workflow": flow, "state": "SUCCEEDED" if index or kind in ("halted", "lost") else kind, "created_at": START - 60 * dice.randint(1, 900) - index,
             "exec_ms": dice.randint(200, 90_000), "wait_ms": dice.randint(0, 9000)} for index in range(3)]
    waits = [{"approval_id": f"a{number:03}", "run_id": runs[0]["run_id"], "workflow": flow, "step": "change", "undo": "restore", "says": "Change data in the web service desk.example.com", "gates": None,
              "expires_at": START + 86400, "request": {"connection": "desk", "op": "POST", "target": "https://desk.example.com/v1/changes", "args": {"number": number}}}] if kind == "WAITING_APPROVAL" else []

    class Server(Handler):
        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            known = {"/api/workspaces": [{"name": "default", "default": True, "halted": kind == "halted"}], "/api/runs": runs, "/api/approvals": waits, "/api/workflows": [{"name": flow, "path": f"{flow}/workflow.py", "steps": ["look", "change"]}],
                     "/api/connections": {"connections": [], "packs": []}, "/api/audit": []}
            self.reply(known.get(path, {"error": "a stand-in"}), 500 if kind == "lost" else 200 if path in known else 404)

    return Server


class Shop(Handler):
    orders: set[str] = set()

    def do_GET(self) -> None:
        name = self.path.rsplit("/", 1)[1]
        self.reply({"/v1/stock": {"low": True, "left": 3}, "/v1/price": {"eur": 12.5}}.get(self.path, {"exists": name in self.orders}))

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/messages":
            self.orders.add(body["id"])
        if self.path == "/v1/lost":  # it does the work, and the answer never comes
            return self.connection.close()
        self.reply({"id": body.get("id", "m1")})

    def do_DELETE(self) -> None:
        self.orders.discard(self.path.rsplit("/", 1)[1])
        self.reply({})


def serve(handler: type[Handler]) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


if __name__ == "__main__":
    print(json.dumps({"nodes": [serve(stand_in(number)) for number in range(int(sys.argv[1]))], "shop": serve(Shop)}), flush=True)
    sys.stdin.read()  # until the test ends
