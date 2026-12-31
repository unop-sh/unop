"""Offline tests: a mock A2A agent for the client, the real server program, and the client with the server."""

import asyncio
import http.client
import json
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from support import SECRET, Sandbox
from unop.contracts import BlockedRequest, Request, Response
from unop_a2a import CARD, A2ADriver
from unop_a2a import server as program


class MockAgent:
    """An A2A 0.1 agent. script gives the behavior of the next requests with a method: lost (apply, no answer), drop (no answer), or an answer."""

    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []  # method, Authorization
        self.script: dict[str, list[Any]] = {}
        self.card_url = ""
        agent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def reply(self, value: Any, status: int = 200) -> None:
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                agent.calls.append(("card", self.headers.get("Authorization") or ""))
                self.reply({"name": "mock", "url": agent.card_url, "version": "1", "capabilities": {}, "skills": []}, 200 if self.path == f"/{CARD}" else 404)

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method, params = body["method"], body["params"]
                agent.calls.append((method, self.headers.get("Authorization") or ""))
                step = agent.script[method].pop(0) if agent.script.get(method) else "ok"
                if step == "drop":
                    return
                if isinstance(step, dict):
                    return self.reply({"jsonrpc": "2.0", "id": body["id"], **step})
                if method == "tasks/send":
                    agent.sent.append(params)
                    agent.tasks[params["id"]] = {"id": params["id"], "status": {"state": "working"}}
                elif method == "tasks/cancel" and agent.tasks[params["id"]]["status"]["state"] == "canceled":
                    return self.reply({"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32002, "message": "no"}})
                elif method == "tasks/cancel":
                    agent.tasks[params["id"]]["status"]["state"] = "canceled"
                task = agent.tasks.get(params["id"])
                if step == "lost":
                    return
                self.reply({"jsonrpc": "2.0", "id": body["id"], **({"result": task} if task else {"error": {"code": -32001, "message": "Task not found"}})})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.card_url = f"{self.url}/a2a"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def count(self, method: str) -> int:
        return sum(name == method for name, _ in self.calls)


@pytest.fixture
def mock() -> Iterator[MockAgent]:
    agent = MockAgent()
    yield agent
    agent.server.shutdown()
    agent.server.server_close()


LOCAL = A2ADriver(allow_insecure_private_network=True)


def go(url: str, op: str, path: str = "a2a", driver: A2ADriver = LOCAL, key: str = "key", **args: Any) -> Response:
    return asyncio.run(driver.send(driver.canonicalize(Request("agent", op, f"{url}/{path}", args)), SECRET, key, 5))


# The client.

CLIENT = '''\
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "caller"
# [tool.unop.connections.agent]
# type = "a2a"
# base_url = "{url}"
# methods = ["DISCOVER", "SEND", "GET", "CANCEL"]
# paths = [".well-known/agent.json", "a2a"]
# secret_ref = "env://UNOP_TEST_TOKEN"
# ///
from unop import Workflow
wf = Workflow()

@wf.undo("cancel_task")
async def cancel_task(ctx, data):
    await ctx.request("agent", "CANCEL", "a2a", id=data["id"], irreversible=True)

@wf.step("ask")
async def ask(ctx) -> dict:
    card = await ctx.request("agent", "DISCOVER", ".well-known/agent.json")
    task = await ctx.request("agent", "SEND", "a2a", undo="cancel_task", message="hello")
    return (await ctx.request("agent", "GET", "a2a", id=task.body["id"], wait_s=20)).body
'''


@pytest.fixture
def caller(tmp_path: Path, mock: MockAgent) -> Sandbox:
    return prepare(tmp_path, mock.url)


def prepare(root: Path, url: str, rule: str = 'methods = ["DISCOVER", "SEND", "GET", "CANCEL"]', network: str = "true") -> Sandbox:
    box = Sandbox(root, None)  # type: ignore[arg-type]
    box.workflow.write_text(CLIENT.format(url=url))
    box.accept()
    box.policy.write_text(f'[connections.agent]\ntype = "a2a"\nbase_url = "{url}"\n{rule}\npaths = ["{CARD}", "a2a"]\nsecret_ref = "env://UNOP_TEST_TOKEN"\n'
                          f'gates = {{ SEND = "allow", CANCEL = "allow" }}\n[plugins.a2a]\nallow_insecure_private_network = {network}\n')
    return box


def no_secret(box: Sandbox, *texts: str) -> None:
    files = [path.read_bytes() for path in (box.work / ".runtime").rglob("*") if path.is_file()]
    assert files and all(SECRET.encode() not in data for data in [*files, *(text.encode() for text in texts)])


def test_a_run_discovers_sends_waits_and_undoes(caller: Sandbox, mock: MockAgent) -> None:
    done = {"id": "x", "status": {"state": "completed"}}
    plan = caller.cli("check", str(caller.workflow), "--json").json
    assert not plan["problems"] and {row["op"]: row["gate"] for row in plan["requests"]} == {"DISCOVER": "allow", "SEND": "allow", "GET": "allow", "CANCEL": "allow"}

    def finish() -> None:
        while mock.count("tasks/get") < 2:  # the look before SEND, and one poll
            time.sleep(0.05)
        next(iter(mock.tasks.values())).update(status=done["status"], artifacts=[{"parts": [{"type": "text", "text": f"echo {SECRET}"}]}])

    threading.Thread(target=finish, daemon=True).start()
    result = caller.run()
    assert result.json["state"] == "SUCCEEDED", result.err
    [params] = mock.sent
    assert params["message"] == {"role": "user", "parts": [{"type": "text", "text": "hello"}]} and params["id"].startswith("unop-")
    assert mock.count("tasks/get") >= 3 and {auth for _, auth in mock.calls} == {f"Bearer {SECRET}"}
    assert "echo [REDACTED]" in result.out
    no_secret(caller, result.out, result.err)
    assert caller.cli("rollback", result.json["run_id"]).code == 0
    assert mock.tasks[params["id"]]["status"]["state"] == "canceled"


def test_policy_decides_by_method_and_path(tmp_path: Path, mock: MockAgent) -> None:
    box = prepare(tmp_path, mock.url, 'methods = ["DISCOVER", "GET"]')
    result = box.run()
    assert result.json["state"] == "FAILED" and "method SEND is not permitted" in result.json["error"] and not mock.sent
    box.policy.write_text(box.policy.read_text().replace('"GET"]', '"GET", "SEND"]').replace('"a2a"]\nsecret', '"other"]\nsecret'))
    result = box.run()
    assert "path a2a is not permitted" in result.json["error"] and not mock.sent


def test_a_send_asks_by_default(caller: Sandbox, mock: MockAgent) -> None:
    caller.policy.write_text(caller.policy.read_text().replace('gates = { SEND = "allow", CANCEL = "allow" }\n', ""))
    assert caller.run().json["state"] == "WAITING_APPROVAL" and not mock.sent


def test_a_private_address_is_refused(tmp_path: Path, mock: MockAgent) -> None:
    result = prepare(tmp_path, mock.url, network="false").run()
    assert result.json["state"] == "FAILED" and "non-public address" in result.json["error"] and not mock.calls


def test_only_the_operator_permits_a_private_address(tmp_path: Path, mock: MockAgent) -> None:
    box = prepare(tmp_path, mock.url)
    box.policy.write_text(box.policy.read_text().partition("[plugins.a2a]")[0])
    box.workflow.write_text(box.workflow.read_text().replace("# ///\nfrom", "# [tool.unop.plugins.a2a]\n# allow_insecure_private_network = true\n# ///\nfrom"))
    box.accept()
    assert "non-public address" in box.run().json["error"] and not mock.calls


def test_a_card_with_a_different_origin_is_refused(caller: Sandbox, mock: MockAgent) -> None:
    other = MockAgent()
    for url in (f"{other.url}/a2a", "http://127.0.0.1:1@evil.example/a2a", "/a2a", None):
        mock.card_url = url  # type: ignore[assignment]
        with pytest.raises(BlockedRequest, match="different origin"):
            go(mock.url, "DISCOVER", CARD)
    mock.card_url = f"{other.url}/a2a"
    result = caller.run()
    assert result.json["state"] == "FAILED" and "different origin" in result.json["error"] and not mock.sent and not other.calls
    no_secret(caller, result.out, result.err)
    other.server.shutdown()
    other.server.server_close()


def test_a_lost_answer_makes_one_task(caller: Sandbox, mock: MockAgent) -> None:
    mock.script = {"tasks/send": ["lost"], "tasks/get": ["ok", "drop"]}  # the first repeat has no answer too
    first = caller.run()
    assert first.json["state"] == "NEEDS_OPERATOR" and len(mock.sent) == 1
    next(iter(mock.tasks.values()))["status"]["state"] = "completed"
    assert caller.cli("resume", first.json["run_id"], "--json").code in (0, 1)
    assert len(mock.sent) == len(mock.tasks) == 1
    [call] = [row for row in caller.calls(first.json["run_id"]) if json.loads(row["request"])["op"] == "SEND"]
    assert call["state"] in ("APPLIED", "UNDONE")


def test_a_repeat_with_the_driver(mock: MockAgent) -> None:
    mock.script = {"tasks/send": ["lost"]}
    assert go(mock.url, "SEND", message="a").effect == "unknown"
    again = go(mock.url, "SEND", message="a")
    assert again.effect == "applied" and len(mock.sent) == 1
    assert go(mock.url, "SEND", key="other", message="a").body != again.body and len(mock.tasks) == 2
    task: Any = again.body
    mock.script = {"tasks/cancel": ["lost"]}
    assert go(mock.url, "CANCEL", id=task["id"]).effect == "unknown"
    canceled: Any = go(mock.url, "CANCEL", id=task["id"]).body
    assert canceled["status"]["state"] == "canceled"


@pytest.mark.parametrize("answer,effect", [
    ({"error": {"code": -32602, "message": "bad"}}, "none"), ({"error": {"code": -32603, "message": "bad"}}, "unknown"),
    ({"result": {"id": "other", "status": {"state": "working"}}}, "unknown"), ({"result": {"kind": "message"}}, "unknown"),
    ({"id": "other", "result": {}}, "unknown"), ({"result": None}, "unknown")])
def test_wrong_answers(mock: MockAgent, answer: dict[str, Any], effect: str) -> None:
    mock.script = {"tasks/send": [answer]}
    assert go(mock.url, "SEND", message="a").effect == effect


def test_an_agent_without_the_old_methods(mock: MockAgent) -> None:
    mock.script = {"tasks/get": [{"error": {"code": -32601, "message": "Method not found"}}]}
    assert go(mock.url, "SEND", message="a").effect == "none" and not mock.sent


def test_the_wait_has_a_limit(mock: MockAgent) -> None:
    task: Any = go(mock.url, "SEND", message="a").body
    start = time.monotonic()
    assert go(mock.url, "GET", id=task["id"], wait_s=1).body == task and 1 <= time.monotonic() - start < 4


@pytest.mark.parametrize("op,path,args", [
    ("tasks/send", "a2a", {"message": "a"}), ("POST", "a2a", {}), ("SEND", "a2a", {}), ("SEND", "a2a", {"message": ""}), ("SEND", "a2a", {"message": "a", "id": "mine"}),
    ("SEND", "a2a", {"message": "a", "pushNotification": {"url": "http://x"}}), ("SEND", "a2a", {"message": "a" * 1024 * 1024}), ("SEND", CARD, {"message": "a"}),
    ("GET", "a2a", {}), ("GET", "a2a", {"id": 1}), ("GET", "a2a", {"id": "a", "wait_s": -1}), ("GET", "a2a", {"id": "a", "wait_s": True}), ("GET", "../a2a", {"id": "a"}),
    ("GET", "a//b", {"id": "a"}), ("GET", "a%2f", {"id": "a"}), ("GET", "a2a?x=1", {"id": "a"}), ("DISCOVER", "a2a", {}), ("CANCEL", "a2a", {"id": "a" * 257})])
def test_wrong_requests(op: str, path: str, args: dict[str, Any]) -> None:
    with pytest.raises(BlockedRequest):
        LOCAL.canonicalize(Request("agent", op, f"https://agent.example/{path}", args))


def test_a_secret_needs_https() -> None:
    class Far(A2ADriver):
        def __init__(self) -> None:
            super().__init__()
            self._http._resolver = lambda host, port: ["8.8.8.8"]

    with pytest.raises(BlockedRequest, match="https"):
        go("http://agent.example", "GET", driver=Far(), id="a")


# The server.

FLOW = '''\
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "{name}"
# tools = ["touch"]
# [tool.unop.connections.api]
# base_url = "http://127.0.0.1:9"
# methods = ["POST"]
# paths = ["/*"]
# ///
import asyncio, os
from pathlib import Path
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx) -> dict:
    text = ctx.vars["event"]["message"]["parts"][0].get("text", "")
    with open("starts", "a") as file:
        file.write("x")
    if text == "approve":
        await ctx.request("api", "POST", "/x", irreversible=True)
    if text == "fail":
        raise ValueError("private detail")
    if text == "slow":
        await asyncio.sleep(60)
    return {{"text": text, "event": dict(ctx.vars["event"]), "token": Path(os.environ["HOME"], ".config/unop/a2a.token").read_text().strip()}}
'''


class Running:
    def __init__(self, box: Sandbox, *options: str) -> None:
        self.box = box
        self.process = subprocess.Popen([sys.executable, "-m", "unop_a2a.server", "--root", str(box.work), "--port", "0", *options],
                                        env=box.env, text=True, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        assert self.process.stderr
        self.log = ""
        while f"/{CARD}" not in self.log:
            line = self.process.stderr.readline()
            assert line, self.log
            self.log += line
        self.port = int(self.log.rpartition("127.0.0.1:")[2].partition("/")[0])
        threading.Thread(target=self._read, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"
        self.token = (box.home / ".config/unop/a2a.token").read_text().strip()

    def _read(self) -> None:
        for line in self.process.stderr or ():
            self.log += line

    def http(self, method: str, path: str, body: bytes = b"", **headers: str) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        connection.request(method, path, body, {"Authorization": f"Bearer {self.token}"} | headers)
        reply = connection.getresponse()
        value = json.loads(reply.read())
        connection.close()
        return reply.status, value

    def rpc(self, method: str, **params: Any) -> Any:
        status, value = self.http("POST", "/a2a", json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params}).encode())
        assert status == 200 and value["id"] == 7
        return value.get("result") or value["error"]["code"]

    def ask(self, id: str, text: str, **more: Any) -> Any:
        return self.rpc("tasks/send", id=id, message={"role": "user", "parts": [{"type": "text", "text": text}]}, **more)

    def wait(self, id: str, state: str) -> Any:
        deadline = time.monotonic() + 30
        while (task := self.rpc("tasks/get", id=id))["status"]["state"] != state:
            assert time.monotonic() < deadline, task
            time.sleep(0.1)
        return task

    def starts(self) -> int:
        file = self.box.work / "starts"
        return len(file.read_text()) if file.exists() else 0

    def stop(self) -> None:
        self.process.send_signal(signal.SIGTERM)
        assert self.process.wait(30) == 0


@pytest.fixture
def box(tmp_path: Path) -> Sandbox:
    box = Sandbox(tmp_path, None)  # type: ignore[arg-type]
    box.workflow.write_text(FLOW.format(name="triage"))
    box.accept()
    return box


@pytest.fixture
def running(box: Sandbox) -> Iterator[Running]:
    server = Running(box, "--workflow", "workflow.py")
    yield server
    server.stop()


def test_the_public_card(running: Running) -> None:
    status, card = running.http("GET", f"/{CARD}", Authorization="")
    assert status == 200 and card["url"] == f"{running.url}/a2a" and card["skills"] == [{"id": "triage", "name": "triage"}]
    assert card["authentication"] == {"schemes": ["Bearer"]} and str(running.box.work) not in json.dumps(card) and "unop" not in json.dumps(card)
    assert (running.box.home / ".config/unop/a2a.token").stat().st_mode & 0o777 == 0o600


def test_the_door(running: Running) -> None:
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {running.token}"}):
        assert running.http("POST", "/a2a", b"{}", **headers)[0] == 401
    for path in ("/a2a", f"/{CARD}"):
        assert running.http("GET", path, Host="evil.example")[0] == 421
        assert running.http("GET", path, Origin="http://evil.example")[0] == 403
    assert running.http("GET", "/a2a")[0] == 405 and running.http("POST", "/other")[0] == 404
    assert running.http("POST", "/a2a", b"{}", **{"Content-Length": str(program.MAX_BODY + 1)})[0] == 413  # the server does not read the body


@pytest.mark.parametrize("body,code", [
    (b"{", -32700), (b"\xff", -32700), (b"[" * 100_000, -32700), (b'{"jsonrpc": "2.0", "id": NaN, "method": "tasks/get"}', -32700), (b"[]", -32600), (b'{"id": 1, "method": "tasks/get"}', -32600),
    (b'{"jsonrpc": "2.0", "method": "tasks/get", "params": {"id": "a"}}', -32600), (b'{"jsonrpc": "2.0", "id": 1, "method": "tasks/approve", "params": {"id": "a"}}', -32601),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {}}', -32601), (b'{"jsonrpc": "2.0", "id": 1, "method": "tasks/get"}', -32602),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "a", "extra": 1}}', -32602), (b'{"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "a"}}', -32001),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "tasks/send", "params": {"id": "a", "message": {"role": "user", "parts": []}}}', -32602)])
def test_wrong_json_rpc(tmp_path: Path, body: bytes, code: int) -> None:
    assert program.answer(program.Agent(tmp_path, []), body)["error"]["code"] == code


def test_send_and_repeat(running: Running) -> None:
    part = {"type": "data", "data": {"empty": None}}
    message = {"role": "user", "parts": [{"type": "text", "text": "hi"}, part]}
    results: list[Any] = []
    threads = [threading.Thread(target=lambda: results.append(running.rpc("tasks/send", id="t 1", sessionId="s", message=message))) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert [task["id"] for task in results] == ["t 1"] * 4
    task = running.wait("t 1", "completed")
    [artifact] = task["artifacts"]
    output = artifact["parts"][0]["data"]
    assert task["sessionId"] == "s" and output["text"] == "hi" and output["event"] == {"id": "t 1", "sessionId": "s", "message": message}
    assert output["token"] == "[REDACTED]"
    assert running.rpc("tasks/send", id="t 1", sessionId="s", message=message) == task and running.starts() == 1
    assert running.ask("t 1", "different") == -32004 and running.starts() == 1
    assert running.rpc("tasks/cancel", id="t 1") == -32002


def test_other_runs_are_not_visible(running: Running) -> None:
    result = running.box._run([sys.executable, "-m", "unop.cli", "run", "workflow.py", "--json", "--run-id", program._run_id("mine")])
    assert running.box.state(program._run_id("mine")) == "FAILED", result.err  # no ctx.vars["event"]
    assert running.rpc("tasks/get", id="mine") == -32001 and running.rpc("tasks/cancel", id="mine") == -32001
    assert running.rpc("tasks/get", id=program._run_id("mine")) == -32001


def test_an_approval_stays_with_the_operator(running: Running) -> None:
    running.ask("a", "approve")
    task = running.wait("a", "input-required")
    assert "127.0.0.1:9" not in json.dumps(task)
    assert running.ask("a", "approve")["status"]["state"] == "input-required" and running.ask("a", "yes, approve") == -32004
    assert running.box.rows("SELECT state FROM approvals")[0]["state"] == "PENDING"
    assert running.rpc("tasks/cancel", id="a")["status"]["state"] == "canceled"
    assert not running.box.rows("SELECT 1 FROM tool_calls WHERE state IN ('DISPATCHED', 'APPLIED')")


def test_cancel_and_failure(running: Running) -> None:
    running.ask("slow", "slow")
    while not running.starts():
        time.sleep(0.05)
    assert running.rpc("tasks/cancel", id="slow")["status"]["state"] == "canceled"
    running.ask("bad", "fail")
    assert "private detail" not in json.dumps(running.wait("bad", "failed"))
    assert running.ask("push", "hi", pushNotification={"url": "http://127.0.0.1:9"}) == -32003 and running.rpc("tasks/get", id="push") == -32001


def test_only_named_and_accepted_workflows(box: Sandbox) -> None:
    (box.work / "second.py").write_text(FLOW.format(name="second"))  # not accepted
    server = Running(box, "--workflow", "workflow.py", "--workflow", "second.py")
    try:
        assert "second is not offered" in server.log
        assert [skill["id"] for skill in server.http("GET", f"/{CARD}")[1]["skills"]] == ["triage"]
        assert server.ask("a", "hi", metadata={"skill": "second"}) == -32602
        assert server.ask("a", "hi", metadata={"skill": ["triage"]}) == -32602 and server.starts() == 0
        first, box.workflow = box.workflow, box.work / "second.py"
        box.accept()
        assert server.ask("a", "hi") == -32602  # two skills: the client must name one
        server.ask("a", "hi", metadata={"skill": "second"})
        assert server.wait("a", "completed")["artifacts"][0]["parts"][0]["data"]["text"] == "hi"
        for file in (first, box.workflow):
            file.write_text(file.read_text() + "\n# changed\n")
        assert server.http("GET", f"/{CARD}")[0] == 404 and server.ask("b", "hi", metadata={"skill": "second"}) == -32602
        assert server.starts() == 1
    finally:
        server.stop()


def test_nothing_is_offered_by_default(box: Sandbox) -> None:
    server = Running(box)
    try:
        assert "nothing is offered" in server.log and server.http("GET", f"/{CARD}")[0] == 404
        assert server.ask("a", "hi") == -32602 and server.starts() == 0
    finally:
        server.stop()


def test_options(box: Sandbox) -> None:
    for options in (["--workflow", "../other.py"], ["--workflow", "absent.py"], ["--workflow", "workflow.py", "--workflow", "workflow.py"], ["--url", "https://a.example/x"]):
        done = subprocess.run([sys.executable, "-m", "unop_a2a.server", "--root", str(box.work), "--port", "0", *options], env=box.env, capture_output=True, timeout=30)
        assert done.returncode in (1, 2), options
    server = Running(box, "--workflow", "workflow.py", "--url", "https://agents.example")
    try:
        assert server.http("GET", f"/{CARD}", Host="agents.example")[1]["url"] == "https://agents.example/a2a"
        (box.home / ".config/unop/a2a.token").chmod(0o644)
        done = subprocess.run([sys.executable, "-m", "unop_a2a.server", "--root", str(box.work), "--port", "0"], env=box.env, capture_output=True, text=True, timeout=30)
        assert done.returncode == 1 and "chmod 600" in done.stderr
    finally:
        server.stop()


def test_a_slow_client_is_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    monkeypatch.setattr(program, "REQUEST_S", 0.5)
    server = program.Server(0, program.Agent(tmp_path, []), "t" * 40)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as client:
        client.sendall(b"POST /a2a HT")
        assert client.recv(10) == b""
    server.shutdown()
    server.server_close()


# The client with the server.

def test_client_and_server(running: Running, tmp_path: Path) -> None:
    caller = prepare(tmp_path / "caller", running.url)
    caller.env["UNOP_TEST_TOKEN"] = running.token
    result = caller.run()
    assert result.json["state"] == "SUCCEEDED", result.err
    task = result.json["output"]["ask"] if "ask" in (result.json["output"] or {}) else result.json["output"]
    assert task["status"]["state"] == "completed" and task["artifacts"][0]["parts"][0]["data"]["text"] == "hello"
    assert running.starts() == 1 and running.token not in result.out + result.err
