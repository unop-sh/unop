"""An agent gets stuck, its numbers in GET /metrics show it, an alert starts a second workflow, and that one repairs the agent.

Real programs and a real network on this computer. Only Prometheus and Alertmanager are not here: watch() reads the same text and has the same rules.
advanced-examples/17 does this with the real ones.
"""

import hashlib
import hmac
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).parent / "self_healing"
TOKENS = {name: f"{name.lower()}-0123456789-0123456789-0123456789" for name in ("DOCTOR_TOKEN", "SCRAPE_TOKEN", "HOOK_SECRET")}
RULES: dict[str, Callable[[Callable[..., float]], bool]] = {
    "AgentNeedsOperator": lambda value: value("unop_runs_needs_operator") > 0,
    "AgentStalled": lambda value: value("unop_run_idle_seconds") > 3,
    "AgentFails": lambda value: value("unop_step_failures_total") >= 2 and value("unop_runs_total", state="FAILED") >= 2}


class Desk(ThreadingHTTPServer):
    """The target system. lose=applied: it does the change and gives no answer. lose=failed: it does nothing and gives no answer."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), DeskHandler)
        self.tickets: list[str] = []
        self.lose, self.ok = "", True
        threading.Thread(target=self.serve_forever, daemon=True).start()


class DeskHandler(BaseHTTPRequestHandler):
    server: Desk

    def log_message(self, *_: Any) -> None: ...

    def answer(self, value: Any, status: int = 200) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            return self.answer({"ok": self.server.ok}, 200 if self.server.ok else 500)
        self.answer({"exists": self.path.removeprefix("/tickets/") in self.server.tickets})

    def do_POST(self) -> None:
        title = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["title"]
        lose, self.server.lose = self.server.lose, ""
        if lose != "failed":
            self.server.tickets.append(title)
        if not lose:
            self.answer({"title": title}, 201)


class Lab:
    def __init__(self, tmp: Path) -> None:
        self.desk = Desk()
        self.agents, self.doctor, config = tmp / "agents", tmp / "doctor", tmp / "home/.config/unop"
        config.mkdir(parents=True)
        self.config = config
        self.env = {"HOME": str(tmp / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)} | TOKENS
        with ThreadingHTTPServer(("127.0.0.1", 0), DeskHandler) as free:
            self.port = free.server_port
        urls = {"https://desk.example.com": f"http://127.0.0.1:{self.desk.server_port}", "https://unop.example.com": f"http://127.0.0.1:{self.port}"}
        for name, folder in (("agent", self.agents), ("doctor", self.doctor)):
            folder.mkdir()
            for file in (HERE / name).iterdir():
                text = file.read_text()
                for old, new in urls.items():
                    text = text.replace(old, new)
                (folder / file.name).write_text(text)
        (config / "policy.toml").write_text(
            f'[connections.desk]\nbase_url = "{urls["https://desk.example.com"]}"\nmethods = ["GET", "POST", "DELETE"]\npaths = ["/health", "/tickets", "/tickets/*"]\nallow_private_network = true\ngates = {{ POST = "allow" }}\n'
            f'[connections.daemon]\nbase_url = "{urls["https://unop.example.com"]}"\nmethods = ["GET", "POST"]\npaths = ["/api/workspaces/agents/*"]\nsecret_ref = "env://DOCTOR_TOKEN"\nallow_private_network = true\ngates = {{ POST = "allow" }}\n')
        (config / "daemon.toml").write_text(
            'metrics_token_ref = "env://SCRAPE_TOKEN"\n[webhooks.agent-alert]\npath = "workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n'
            f'[workspaces.agents]\npath = "{self.agents}"\n[users.doctor]\ntoken_ref = "env://DOCTOR_TOKEN"\nrole = "operator"\n')
        self.process = subprocess.Popen([sys.executable, "-m", "unop_daemon.server", "--root", str(self.doctor), "--port", str(self.port)], env=self.env, cwd=tmp, text=True, stderr=subprocess.PIPE)
        assert self.process.stderr
        line = self.process.stderr.readline()
        assert "http://" in line, line + self.process.stderr.read()

    def send(self, method: str, path: str, body: Any = None, token: str = "", **headers: str) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        raw = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        value = token or (self.config / "daemon.token").read_text().strip()
        connection.request(method, path, raw, {key.replace("_", "-"): text for key, text in headers.items()} or {"Authorization": f"Bearer {value}"})
        reply = connection.getresponse()
        data = reply.read()
        connection.close()
        return reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else data.decode()

    def start(self, title: str) -> str:
        status, run = self.send("POST", "/api/workspaces/agents/runs", {"path": "workflow.py", "vars": {"title": title}})
        assert status == 202 and run["run_id"], run
        return str(run["run_id"])

    def agent(self, run_id: str) -> Any:
        return self.send("GET", f"/api/workspaces/agents/runs/{run_id}")[1]

    def numbers(self) -> Callable[..., float]:
        """What Prometheus reads, with the token that opens only this address."""
        status, text = self.send("GET", "/metrics", token=TOKENS["SCRAPE_TOKEN"])
        assert status == 200
        samples = [(name, dict(re.findall(r'(\w+)="([^"]*)"', labels or "")), float(value)) for name, labels, value in re.findall(r"^(\w+)(?:\{(.*)\})? (\S+)$", text, re.M)]

        def value(name: str, **labels: str) -> float:
            return sum(number for found, has, number in samples if found == name and has.get("workflow") == "ticket-agent" and has.get("workspace") == "agents" and labels.items() <= has.items())
        return value

    def watch(self, alert: str) -> Any:
        """The rule fires, the signed webhook starts the doctor, and the doctor ends."""
        wait(lambda: RULES[alert](self.numbers()), alert)
        body = json.dumps({"alert": alert, "workflow": "ticket-agent", "started": str(time.time())}).encode()
        stamp = str(int(time.time()))
        mac = hmac.new(TOKENS["HOOK_SECRET"].encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        status, run = self.send("POST", "/hooks/agent-alert", body, X_Unop_Timestamp=stamp, X_Unop_Signature=f"sha256={mac}")
        assert status == 202 and run["run_id"], (run, self.send("POST", "/api/runs", {"path": "workflow.py", "vars": {"event": json.loads(body)}}))
        return wait(lambda: (row := self.send("GET", f"/api/runs/{run['run_id']}")[1])["state"] in ("SUCCEEDED", "FAILED", "NEEDS_OPERATOR", "WAITING_APPROVAL") and row, "the doctor")

    def close(self) -> None:
        self.process.send_signal(signal.SIGTERM)
        self.process.communicate(timeout=30)
        self.desk.shutdown()
        self.desk.server_close()


def wait[T](condition: Callable[[], T], what: str, seconds: float = 40) -> T:
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, f"timeout: {what}"
        time.sleep(0.2)
    return value


@pytest.fixture
def lab(tmp_path: Path) -> Iterator[Lab]:
    made = Lab(tmp_path)
    yield made
    made.close()


@pytest.mark.parametrize("effect", ["applied", "failed"])
def test_a_call_with_an_unknown_effect(lab: Lab, effect: str) -> None:
    """The desk gives no answer. The doctor looks if the ticket is there, tells the agent, and settles the call."""
    lab.desk.lose = effect
    run = lab.start("printer")
    wait(lambda: lab.agent(run)["state"] == "NEEDS_OPERATOR", "the agent is stuck")
    assert len(lab.desk.tickets) == (effect == "applied")
    doctor = lab.watch("AgentNeedsOperator")
    assert doctor["state"] == "SUCCEEDED", (doctor["error"], lab.agent(run)["error"], [(step["step"], step["state"], [(call["request"]["op"], call["state"]) for call in step["calls"]]) for step in doctor["steps"]])
    healed = lab.agent(run)
    assert healed["state"] == "SUCCEEDED" and lab.desk.tickets == ["printer"]  # one ticket, in both cases
    assert ("exists. Do not open it again" if effect == "applied" else "It is open now") in healed["output"]  # the next model call got the directive
    numbers = lab.numbers()
    assert numbers("unop_runs_needs_operator") == 0 and numbers("unop_runs_total", state="NEEDS_OPERATOR") == 1 and numbers("unop_runs_total", state="SUCCEEDED") == 1
    events = lab.send("GET", f"/api/workspaces/agents/runs/{run}/events")[1]
    assert next(event["payload"]["settled_by"] for event in events if "settled_by" in event["payload"]).startswith("doctor (uid:")


def test_an_agent_whose_process_ended(lab: Lab) -> None:
    (lab.agents / "hang").touch()
    run = lab.start("screen")
    wait(lambda: (lab.agents / "hangs").exists(), "the agent works")
    found = subprocess.run(["ps", "-axwwo", "pid=,command="], capture_output=True, text=True).stdout
    [child] = [int(line.split()[0]) for line in found.splitlines() if f"--run-id {run}" in line]
    os.kill(child, signal.SIGKILL)  # no last word in the journal: the state stays RUNNING
    time.sleep(0.5)
    assert lab.agent(run)["state"] == "RUNNING"
    assert lab.watch("AgentStalled")["state"] == "SUCCEEDED"
    assert lab.agent(run)["state"] == "SUCCEEDED" and lab.desk.tickets == ["screen"]


def test_an_agent_that_fails_again_and_again(lab: Lab) -> None:
    lab.desk.ok = False
    for title in ("one", "two"):
        run = lab.start(title)
        wait(lambda run=run: lab.agent(run)["state"] == "FAILED", "the agent fails")  # type: ignore[misc]
    assert lab.watch("AgentFails")["state"] == "FAILED" and lab.desk.tickets == []  # the cause is still there: no new run
    lab.desk.ok = True
    doctor = lab.watch("AgentFails")
    assert doctor["state"] == "SUCCEEDED" and doctor["output"].startswith("fork: ") and lab.desk.tickets == ["two"]


def test_the_doctor_has_few_rights(lab: Lab) -> None:
    run = lab.start("mouse")
    wait(lambda: lab.agent(run)["state"] == "SUCCEEDED", "the agent")
    for action in ("rollback", "kill"):
        assert lab.send("POST", f"/api/workspaces/agents/runs/{run}/{action}", {}, TOKENS["DOCTOR_TOKEN"])[0] == 403
    assert lab.send("POST", "/api/workspaces/agents/approvals/x", {"grant": True}, TOKENS["DOCTOR_TOKEN"])[0] == 403
    status, answer = lab.send("POST", f"/api/workspaces/agents/runs/{run}/settle", {"calls": {"x": "applied"}}, TOKENS["DOCTOR_TOKEN"])
    assert status == 409 and "NEEDS_OPERATOR" in answer["error"]
    assert lab.send("GET", "/api/runs", token=TOKENS["SCRAPE_TOKEN"])[0] == 401 and lab.send("GET", "/metrics", token="x" * 40)[0] == 401
