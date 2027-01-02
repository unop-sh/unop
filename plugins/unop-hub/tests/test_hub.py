"""Black-box tests: a real hub process, real daemons in private homes, and hostile nodes."""

import http.client
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from unop_hub import nodes as nodes_module
from unop_hub.nodes import HubError, Node, NodeError, NodeTable
from unop_hub.server import UI, permitted
from unop_hub.sql import select

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "{name}"
# tools = ["note"]
# ///
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall

class Model:
    def spec(self, model):
        return RunnerSpec("model", "1", "m", {{}}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        await invoke(ToolCall("1", "note", {{"text": "hi"}}))
        return AgentDone("done", "m", {{}})

wf = Workflow(runner=Model())

@wf.tool(irreversible=True)
async def note(ctx, text: str) -> str:
    with open("notes", "a") as file:
        file.write(text)
    return text

@wf.step("work")
async def work(ctx):
    {body}
'''
ECHO = 'return dict(ctx.vars)'
ASK = 'return await ctx.agent.run("go", tools=["note"])'
FAIL = 'raise ValueError("broken")'
TOKEN = "node-t0ken-that-must-never-leak-0123456789"


class Reply(NamedTuple):
    status: int
    data: Any
    headers: Any


def send(port: int, token: str, method: str, path: str, body: Any = None, **headers: str) -> Reply:
    auth = headers.pop("auth", f"Bearer {token}")
    sent = {key.replace("_", "-"): value for key, value in headers.items()} | ({"Authorization": auth} if auth else {})
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=50)
    connection.request(method, path, None if body is None else json.dumps(body).encode(), sent)
    reply = connection.getresponse()
    data = reply.read()
    connection.close()
    return Reply(reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else data, reply.headers)


def wait[T](condition: Callable[[], T], seconds: float = 25) -> T:
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < deadline, "timeout"
        time.sleep(0.05)
    return value


class Program:
    """A daemon or a hub, with a private home."""

    def __init__(self, tmp: Path, *command: str) -> None:
        self.home, self.root, self.command = tmp / "home", tmp / "work", command
        self.config = self.home / ".config/unop"
        self.config.mkdir(parents=True)
        self.root.mkdir()
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "FAKE": TOKEN,
                    "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
        self.process: subprocess.Popen[str] | None = None
        self.port = 0

    def start(self) -> None:
        self.process = subprocess.Popen([sys.executable, "-m", *self.command, "--port", "0"], env=self.env, cwd=self.root,
                                        text=True, stderr=subprocess.PIPE)
        assert self.process.stderr
        line = self.process.stderr.readline()
        assert "http://127.0.0.1:" in line, line + self.process.stderr.read()
        self.port = int(line.rsplit(":", 1)[1].split("/")[0])
        self.process.stderr.readline()

    def stop(self) -> str:
        if self.process is None:
            return ""
        self.process.send_signal(signal.SIGTERM)
        error = self.process.communicate(timeout=20)[1]
        self.process = None
        return error

    @property
    def token(self) -> str:
        return (self.config / f"{self.command[0].split('.')[0].removeprefix('unop_')}.token").read_text().strip()

    def send(self, method: str, path: str, body: Any = None, **headers: str) -> Reply:
        return send(self.port, self.token, method, path, body, **headers)


class Fake(BaseHTTPRequestHandler):
    """A hostile node. The first part of the server name selects its behavior."""

    server: Any

    def log_message(self, format: str, *args: Any) -> None: ...

    def do_GET(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))  # a close with unread data resets the connection
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization")))
        self.server.behavior(self)

    do_POST = do_GET

    def reply(self, raw: bytes, status: int = 200, **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def fake() -> Iterator[Callable[[Callable[[Fake], None]], Any]]:
    servers = []

    def make(behavior: Callable[[Fake], None]) -> Any:
        server: Any = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        server.daemon_threads, server.block_on_close = True, False
        server.behavior, server.seen, server.url = behavior, [], f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def program(tmp_path: Path) -> Iterator[Callable[..., Program]]:
    programs: list[Program] = []

    def make(name: str, *command: str) -> Program:
        programs.append(Program(tmp_path / name, *command))
        return programs[-1]

    yield make
    for item in programs:
        item.stop()


def daemon(program: Callable[..., Program], name: str, **flows: str) -> Program:
    box = program(name, "unop_daemon.server")
    (box.config / "policy.toml").write_text('tools = ["note"]\n')
    for flow, body in flows.items():
        (box.root / flow).mkdir()
        (box.root / flow / "workflow.py").write_text(FLOW.format(name=flow, body=body))
    box.start()
    return box


def hub(program: Callable[..., Program], **urls: str | Program) -> Program:
    box = program("hub", "unop_hub")
    lines = []
    for name, target in urls.items():
        url = target if isinstance(target, str) else f"http://127.0.0.1:{target.port}"
        ref = "env://FAKE" if isinstance(target, str) else f"file://{target.config}/daemon.token"
        lines.append(f'[nodes.{name}]\nurl = "{url}"\ntoken_ref = "{ref}"\n')
    (box.config / "hub.toml").write_text("".join(lines))
    box.start()
    return box


def closed_port() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def make_node(url: str, ref: str = "env://FAKE") -> Node:
    return Node("bad", NodeTable(url=url, token_ref=ref))


def test_two_daemons(program: Callable[..., Program]) -> None:
    one = daemon(program, "one", echo=ECHO, fail=FAIL)
    two = daemon(program, "two", ask=ASK, other=ECHO)
    box = hub(program, one=one, two=two)

    def start(node: str, flow: str) -> str:
        reply = box.send("POST", f"/api/nodes/{node}/runs", {"path": f"{flow}/workflow.py", "vars": {"team": "ops"}, "extra": 1})
        assert reply.status == 202, reply
        return str(reply.data["run_id"])

    def until(node: str, run_id: str, state: str) -> Any:
        return wait(lambda: (run := box.send("GET", f"/api/nodes/{node}/runs/{run_id}").data)["state"] == state and run)

    assert {item["name"] for item in box.send("GET", "/api/nodes/one/workflows").data} == {"echo", "fail"}
    good = start("one", "echo")
    assert until("one", good, "SUCCEEDED")["output"] == {"team": "ops"}
    bad = start("one", "fail")
    until("one", bad, "FAILED")
    ask = start("two", "ask")
    [item] = wait(lambda: box.send("GET", "/api/approvals").data)
    assert (item["node"], item["run_id"], item["step"], item["request"]["target"]) == ("two", ask, "work", "note")
    steer = f"runs/{ask}/steer"
    assert box.send("POST", f"/api/nodes/two/{steer}", {"message": "Be short.", "grant": True}).status == 202
    assert box.send("POST", f"/api/nodes/one/{steer}", {"message": "Be short."}).status == 404
    assert box.send("GET", f"/api/nodes/two/runs/{ask}").data["steers"][0]["message"] == "Be short."
    # An approval of one node has no effect through a different node, and the node checks the form of the decision.
    assert box.send("POST", f"/api/nodes/one/approvals/{item['approval_id']}", {"grant": True}).status == 404
    assert box.send("POST", f"/api/nodes/two/approvals/{item['approval_id']}", {"grant": "yes"}).status == 400
    assert not (two.root / "notes").exists()
    assert box.send("POST", f"/api/nodes/two/approvals/{item['approval_id']}", {"grant": True}).status == 202
    until("two", ask, "SUCCEEDED")
    assert (two.root / "notes").read_text() == "hi" and not (one.root / "notes").exists()

    runs = wait(lambda: len(rows := box.send("GET", "/api/runs").data) == 3 and all(
        row["state"] in ("SUCCEEDED", "FAILED") for row in rows) and rows)
    assert [(run["node"], run["run_id"]) for run in runs] == [("two", ask), ("one", bad), ("one", good)]
    states = box.send("GET", "/api/nodes").data
    assert all(state["reachable"] and state["last_answer"] for state in states)

    # The policy of the node is the only policy. The hub reports the refusal.
    (two.config / "policy.toml").write_text("tools = []\n")
    refused = box.send("POST", "/api/nodes/two/runs", {"path": "ask/workflow.py", "accept": True, "policy": {"tools": ["note"]}})
    assert refused.data.get("run_id") is None or until("two", refused.data["run_id"], "FAILED")
    assert (two.root / "notes").read_text() == "hi"

    def ask_hub(text: str) -> Any:
        return box.send("GET", f"/api/query?{text}").data

    everything = ask_hub("node=one&group_by=workflow&duration=1")
    assert everything["complete"] and [(row["group"], row["count"], row["failures"]) for row in everything["rows"]] == [
        ("echo", 1, 0), ("fail", 1, 1)]
    assert all(row["duration_s"]["known"] == 1 and 0 <= row["duration_s"]["average"] < 30 for row in everything["rows"])
    assert ask_hub("node=one&duration=1")["rows"][0]["duration_s"]["known"] == 2  # the second question has no new event
    assert [{key: row[key] for key in ("group", "count", "failures", "input_tokens")} for row in ask_hub("node=one&state=FAILED")["rows"]] == [
        {"group": "all", "count": 1, "failures": 1, "input_tokens": 0}]
    assert ask_hub("node=one&step=work&group_by=state")["unit"] == "step"
    assert ask_hub("node=one&step=absent")["rows"][0]["count"] == 0
    assert ask_hub("node=one&until=2001-01-01")["rows"][0]["count"] == 0
    assert ask_hub("node=one&since=2001-01-01")["rows"][0]["count"] == 2
    for wrong in ("sql=SELECT", "group_by=output", "since=yesterday", "duration=2", "step=a&duration=1", "node=x", "state=A&state=B"):
        assert box.send("GET", f"/api/query?{wrong}").status == 400, wrong
    command = subprocess.run([sys.executable, "-m", "unop_hub", "query", "--node", "one", "--group-by", "workflow"], env=box.env,
                             capture_output=True, text=True, timeout=30)
    assert command.returncode == 0 and [row["count"] for row in json.loads(command.stdout)["rows"]] == [1, 1], command.stderr

    # Stop all: all confirm. Then one node is dead: partial failure, and its last data stays with a mark.
    stopped = box.send("POST", "/api/kill-all", {})
    assert stopped.status == 200 and stopped.data["all_stopped"] and len(stopped.data["nodes"]) == 2
    assert wait(lambda: all(state["halted"] for state in box.send("GET", "/api/nodes").data))
    assert box.send("POST", "/api/nodes/one/rearm", {}).status == 200
    one_token = one.token
    one.stop()
    [dead] = wait(lambda: [state for state in box.send("GET", "/api/nodes").data if state["error"] == "the connection was refused"])
    assert dead["name"] == "one" and dead["last_answer"] and not dead["reachable"]
    partial = box.send("POST", "/api/kill-all", {})
    assert partial.status == 207 and not partial.data["all_stopped"]
    assert {row["node"]: row["stopped"] for row in partial.data["nodes"]} == {"one": False, "two": True}
    assert {run["node"] for run in box.send("GET", "/api/runs").data} == {"one", "two"}
    lost = box.send("POST", f"/api/nodes/one/runs/{good}/kill", {})
    assert lost.status == 502 and "did not get the action" in lost.data["error"]
    assert not ask_hub("")["complete"] and ask_hub("node=two")["complete"]
    everything_sent = json.dumps([box.send("GET", path).data for path in ("/api/nodes", "/api/runs", "/api/query")]) + box.stop()
    assert one_token not in everything_sent and two.token not in everything_sent


def test_slow_node_does_not_block(program: Callable[..., Program], fake: Any) -> None:
    good = daemon(program, "good", echo=ECHO)
    slow = fake(lambda handler: time.sleep(60))
    box = hub(program, good=good, slow=slow.url, dead=closed_port())
    wait(lambda: any(state["reachable"] for state in box.send("GET", "/api/nodes").data))
    wait(lambda: slow.seen)
    begin = time.monotonic()
    states = {state["name"]: state for state in box.send("GET", "/api/nodes").data}
    assert box.send("GET", "/api/runs").status == 200 and time.monotonic() - begin < 1
    assert states["good"]["reachable"] and not states["slow"]["reachable"] and not states["dead"]["reachable"]
    assert states["slow"]["last_answer"] is None
    answer = box.send("GET", "/api/query")
    assert time.monotonic() - begin < 10 and answer.data["rows"][0]["count"] == 0
    assert {row["node"]: row["complete"] for row in answer.data["nodes"]} == {"good": True, "slow": False, "dead": False}


def drip(handler: Fake) -> None:
    handler.send_response(200)
    handler.end_headers()
    for _ in range(100):
        handler.wfile.write(b" ")
        time.sleep(0.1)


def echo_token(handler: Fake) -> None:
    handler.reply(json.dumps({"error": handler.headers["Authorization"], "text": "\ud800"}).encode())


@pytest.mark.parametrize("behavior, message", [
    (lambda handler: handler.reply(b"", 302, Location="http://127.0.0.1:1/"), "redirect"),
    (lambda handler: handler.reply(b" " * (nodes_module.MAX_REPLY + 2)), "too large"),
    (lambda handler: handler.reply(b"[" * 200_000), "not valid JSON"),
    (lambda handler: handler.reply(b'{"a": NaN}'), "not valid JSON"),
    (lambda handler: handler.reply(b"<html>"), "not valid JSON"),
    (lambda handler: handler.reply(b"{}", 401), "refused the hub"),
    (lambda handler: handler.wfile.write(b"SSH-2.0\r\n"), "not HTTP"),
    (drip, "no answer in time"),
])
def test_hostile_reply(fake: Any, monkeypatch: pytest.MonkeyPatch, behavior: Any, message: str) -> None:
    monkeypatch.setenv("FAKE", TOKEN)
    server = fake(behavior)
    begin = time.monotonic()
    with pytest.raises(NodeError, match=message) as error:
        make_node(server.url).call("GET", "/api/runs", seconds=1)
    assert time.monotonic() - begin < 3 and TOKEN not in str(error.value) and len(server.seen) == 1


@pytest.mark.parametrize("line", [b"data: [1]", b"data: {", b'data: {"seq": "1", "run_id": "a", "at": 1, "type": "x"}', b'data: {"seq": 1}'])
def test_hostile_stream(fake: Any, monkeypatch: pytest.MonkeyPatch, line: bytes) -> None:
    monkeypatch.setenv("FAKE", TOKEN)
    with pytest.raises(NodeError, match="stream is not valid"):
        make_node(fake(lambda handler: handler.reply(line + b"\n\n")).url).spans({"name": "default", "default": True}, 3)


SPACE = [{"name": "default", "default": True, "halted": False}]


@pytest.mark.parametrize("rows", [
    {}, [1], [{"run_id": "../x", "workflow": "a", "state": "b", "created_at": 1}],
    [{"run_id": "x", "workflow": "a", "state": [], "created_at": 1}], [{"run_id": "x", "workflow": "a", "state": "b", "created_at": 1e300}],
    [{"run_id": "x", "workflow": "a", "state": "b", "created_at": True}]])
def test_wrong_form_keeps_the_last_data(fake: Any, monkeypatch: pytest.MonkeyPatch, rows: Any) -> None:
    monkeypatch.setenv("FAKE", TOKEN)
    node = make_node(fake(lambda handler: handler.reply(json.dumps(SPACE if handler.path == "/api/workspaces" else rows).encode())).url)
    node.runs, node.last_answer = [{"run_id": "old"}], 5.0
    node.refresh()
    assert node.runs == [{"run_id": "old"}] and node.last_answer == 5.0 and "wrong form" in str(node.error)


@pytest.mark.parametrize("spaces", [{}, [], [1], [{"name": "../x", "default": True}], [{"name": "a", "default": False}], [*SPACE, *SPACE],
                                    [{"name": f"w{number}", "default": not number} for number in range(101)]])
def test_wrong_workspaces_are_refused(fake: Any, monkeypatch: pytest.MonkeyPatch, spaces: Any) -> None:
    monkeypatch.setenv("FAKE", TOKEN)
    node = make_node(fake(lambda handler: handler.reply(json.dumps(spaces).encode())).url)
    node.refresh()
    assert node.workspaces == [] and node.last_answer is None and "wrong form" in str(node.error)


def test_workspaces_of_a_node(program: Callable[..., Program]) -> None:
    """One daemon with three workspaces. A stop, a run, and an approval stay in their workspace."""
    server = program("server", "unop_daemon.server", "--workspace", "team-a=../a", "--workspace", "team-b=../b", "--root", ".")
    (server.config / "policy.toml").write_text('tools = ["note"]\n')
    for name, body in {"a": ASK, "b": ECHO, "work": ECHO}.items():
        (server.home.parent / name / "flow").mkdir(parents=True)
        (server.home.parent / name / "flow/workflow.py").write_text(FLOW.format(name=f"flow-{name}", body=body))
    server.start()
    box = hub(program, one=server)
    names = ["default", "team-a", "team-b"]
    wait(lambda: [space["name"] for space in box.send("GET", "/api/nodes").data[0]["workspaces"]] == names)
    where = "/api/nodes/one/workspaces/team-a"
    assert [item["name"] for item in box.send("GET", f"{where}/workflows").data] == ["flow-a"]
    assert [item["name"] for item in box.send("GET", "/api/nodes/one/workflows").data] == ["flow-work"]
    run = box.send("POST", f"{where}/runs", {"path": "flow/workflow.py"}).data["run_id"]
    [approval] = wait(lambda: box.send("GET", "/api/approvals").data)
    assert (approval["node"], approval["workspace"], approval["run_id"]) == ("one", "team-a", run)
    assert box.send("GET", f"{where}/runs/{run}").data["workspace"] == "team-a"
    assert box.send("GET", f"/api/nodes/one/workspaces/team-b/runs/{run}").status == 502  # it is not there
    assert box.send("POST", f"/api/nodes/one/workspaces/team-b/approvals/{approval['approval_id']}", {"grant": True}).status == 404
    assert box.send("POST", f"{where}/approvals/{approval['approval_id']}", {"grant": True}).status == 202
    wait(lambda: box.send("GET", f"{where}/runs/{run}").data["state"] == "SUCCEEDED")
    for name in ("default", "team-b"):  # the name of the default workspace is an address too
        assert box.send("POST", f"/api/nodes/one/workspaces/{name}/runs", {"path": "flow/workflow.py"}).status == 202
    wait(lambda: box.send("GET", "/api/query?state=SUCCEEDED").data["rows"][0]["count"] == 3)
    answer = box.send("GET", "/api/query?group_by=workspace&duration=1").data
    assert [(row["group"], row["count"], row["duration_s"]["known"]) for row in answer["rows"]] == [(name, 1, 1) for name in names]
    assert box.send("GET", "/api/query?workspace=team-b&group_by=workflow").data["rows"][0]["group"] == "flow-b"
    # A stop of one workspace leaves the others open. The stop for all servers reaches each workspace.
    halted = lambda: {space["name"] for space in box.send("GET", "/api/nodes").data[0]["workspaces"] if space["halted"]}
    assert box.send("POST", f"{where}/kill-all", {}).status == 200
    wait(lambda: halted() == {"team-a"})
    assert box.send("POST", f"{where}/runs", {"path": "flow/workflow.py"}).data["state"] == "REFUSED"
    assert box.send("POST", "/api/nodes/one/workspaces/team-b/runs", {"path": "flow/workflow.py"}).data["run_id"]
    everything = box.send("POST", "/api/kill-all", {})
    assert everything.status == 200 and all(name in everything.data["nodes"][0]["detail"] for name in names)
    wait(lambda: halted() == set(names))
    assert box.send("POST", f"{where}/rearm", {}).status == 200
    wait(lambda: halted() == {"default", "team-b"})


def test_the_address_of_ipv6(program: Callable[..., Program]) -> None:
    box = program("hub", "unop_hub", "--host", "::1", "--port", "0")
    (box.config / "hub.toml").write_text('[nodes.one]\nurl = "http://127.0.0.1:1"\ntoken_ref = "env://FAKE"\n')
    process = subprocess.Popen([sys.executable, "-m", *box.command], env=box.env, cwd=box.root, text=True, stderr=subprocess.PIPE)
    try:
        assert process.stderr
        line = process.stderr.readline()
        assert "http://[::1]:" in line, line
        connection = http.client.HTTPConnection("::1", int(line.rsplit(":", 1)[1].split("/")[0]), timeout=30)  # it sends Host: [::1]:PORT, as a browser does
        connection.request("GET", "/login")
        assert connection.getresponse().status == 200
        connection.close()
    finally:
        process.terminate()
        process.communicate(timeout=20)


def test_names_of_a_proxy_for_the_page(program: Callable[..., Program]) -> None:
    box = program("hub", "unop_hub", "--host", "127.0.0.1")
    (box.config / "hub.toml").write_text('host = "192.0.2.1"\nconsole_hosts = ["console.example.com"]\nallowed_hosts = ["hub.example.com"]\n')
    box.start()  # --host wins: 192.0.2.1 is not an address of this computer
    assert box.send("GET", "/api/nodes", Host="console.example.com").status == 200
    assert box.send("GET", "/api/nodes", Host="hub.example.com").status == 421
    login = {"auth": "", "Host": "console.example.com"}
    reply = box.send("POST", "/login", {"token": box.token}, **login, Origin="https://console.example.com")
    assert reply.status == 200 and "; Secure" in reply.headers["Set-Cookie"]
    assert box.send("POST", "/login", {"token": box.token}, **login, Origin="https://evil.example").status == 403


def test_node_that_returns_the_token(program: Callable[..., Program], fake: Any) -> None:
    server = fake(echo_token)
    box = hub(program, bad=server.url)
    reply = box.send("POST", "/api/nodes/bad/rearm", {})
    assert reply.status == 200 and reply.data == {"error": "Bearer [REDACTED]", "text": "\ud800"}
    assert ("POST", "/api/rearm", f"Bearer {TOKEN}") in server.seen
    assert TOKEN not in json.dumps(box.send("GET", "/api/nodes").data) + box.stop()
    assert all(TOKEN.encode() not in path.read_bytes() for path in box.home.rglob("*") if path.is_file())


def test_lost_answer_is_not_known(program: Callable[..., Program], fake: Any) -> None:
    box = hub(program, bad=fake(lambda handler: None).url)
    reply = box.send("POST", "/api/kill-all", {})
    assert reply.status == 207 and reply.data["nodes"][0]["stopped"] is None
    assert "does not know" in box.send("POST", "/api/nodes/bad/kill-all", {}).data["error"]


@pytest.mark.parametrize("url, ref", [
    ("http://example.com", "env://A"), ("http://10.0.0.1:7070", "env://A"), ("http://127.0.0.1.example.com", "env://A"),
    ("https://user:pass@example.com", "env://A"), ("https://example.com/path", "env://A"), ("https://example.com?a=1", "env://A"),
    ("https://example.com:99999", "env://A"), ("ftp://example.com", "env://A"), ("https://", "env://A"),
    ("https://example.com", "plain-token")])
def test_unsafe_node_is_refused(url: str, ref: str) -> None:
    with pytest.raises(HubError) as error:
        make_node(url, ref)
    assert "plain-token" not in str(error.value) and "user:pass" not in str(error.value)


def test_missing_or_bad_token_sends_nothing(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    server = fake(lambda handler: handler.reply(b"{}"))
    monkeypatch.delenv("FAKE", raising=False)
    with pytest.raises(NodeError, match="not available"):
        make_node(server.url).get("/api/runs")
    monkeypatch.setenv("FAKE", "bad\r\nX-Evil: 1")
    with pytest.raises(NodeError, match="not valid") as error:
        make_node(server.url).get("/api/runs")
    assert "Evil" not in str(error.value) and not server.seen


def test_allowlist() -> None:
    assert permitted(["runs"], {"path": "a", "vars": {}, "policy": 1}) == ("/api/runs", {"path": "a", "vars": {}})
    assert permitted(["runs", "a-1", "fork"], {"from": "x"}) == ("/api/runs/a-1/fork", {"from": "x"})
    assert permitted(["runs", "a", "steer"], {"message": "m", "actor": "x"}) == ("/api/runs/a/steer", {"message": "m"})
    assert permitted(["workspaces", "a", "rearm"], {}) == ("/api/workspaces/a/rearm", {})
    assert permitted(["workspaces", "kill-all"], {}) == ("/api/workspaces/kill-all", {})
    for path in (["runs", "a", "accept"], ["runs", "..", "kill"], ["runs", "a%2f..", "kill"], ["runs", "a?b", "kill"],
                 ["runs", "a\r\nX: 1", "kill"], ["login"], ["hooks", "x"], ["approvals", ""], ["approvals", "a", "b"], ["policy"], [], ["workspaces", "a"],
                 ["workspaces", "A", "rearm"], ["workspaces", "..", "rearm"], ["workspaces", "a", "workspaces", "b", "rearm"], ["workspaces", "a", "login"]):
        with pytest.raises(LookupError):
            permitted(path, {})


def test_local_security(program: Callable[..., Program]) -> None:
    box = hub(program)
    origin = f"http://127.0.0.1:{box.port}"
    assert (box.config / "hub.token").stat().st_mode & 0o777 == 0o600
    for path in ("/api/nodes", "/api/runs", "/api/approvals", "/api/query", "/api/nodes/x/workflows"):
        assert box.send("GET", path, auth="").status == 401 and box.send("GET", path, auth="Bearer wrong").status == 401
    assert box.send("POST", "/api/kill-all", {}, auth="").status == 401
    assert box.send("GET", "/api/nodes", Host="evil.example").status == 421
    assert box.send("POST", "/api/kill-all", {}, Origin="http://evil.example").status == 403
    assert box.send("POST", "/login", {"token": box.token}, auth="").status == 403
    assert box.send("POST", "/login", {"token": "wrong"}, auth="", Origin=origin).status == 401
    reply = box.send("POST", "/login", {"token": box.token}, auth="", Origin=origin)
    cookie = reply.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and box.token not in cookie
    cookie = cookie.split(";")[0]
    assert box.send("GET", "/api/nodes", auth="", Cookie=cookie).data == []
    assert box.send("POST", "/api/kill-all", {}, auth="", Cookie=cookie).status == 403
    assert box.send("POST", "/api/kill-all", {}, auth="", Cookie=cookie, Origin=origin).status == 200
    assert box.send("POST", "/api/nodes/none/rearm", {}).status == 404
    assert box.send("GET", "/../server.py").status == 404 and box.send("GET", "/%2e%2e/server.py").status == 404
    for page in ("/", "/login", "/app.js", "/style.css", "/tokens.css", "/theme.css", "/kit.js", "/run.js"):
        reply = box.send("GET", page, auth="")
        assert reply.status == 200 and "default-src 'self'" in reply.headers["Content-Security-Policy"]
    box.stop()
    (box.config / "hub.token").chmod(0o644)
    refused = subprocess.run([sys.executable, "-m", "unop_hub", "--port", "0"], env=box.env, capture_output=True, text=True, timeout=20)
    assert refused.returncode == 1 and "chmod 600" in refused.stderr


def test_page_shows_text_only() -> None:
    script = (UI / "app.js").read_text()
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", script)
    for page in ("index.html", "login.html"):
        assert not re.search(r"<script(?![^>]*\ssrc=)|<style|\sstyle=|\son\w+=", (UI / page).read_text())


def test_sql_only_reads(tmp_path: Path) -> None:
    (tmp_path / ".runtime").mkdir()
    path = tmp_path / ".runtime/journal.db"
    connection = sqlite3.connect(path)
    connection.executescript("CREATE TABLE runs(run_id TEXT, state TEXT); INSERT INTO runs VALUES ('a', 'FAILED'), ('b', 'FAILED')")
    connection.close()
    assert list(select(tmp_path, "SELECT state, count(*) AS n FROM runs GROUP BY state")) == [{"state": "FAILED", "n": 2}]
    before = path.read_bytes()
    for statement in ("DELETE FROM runs", "UPDATE runs SET state = 'x'", "DROP TABLE runs", "CREATE TEMP TABLE x(a)", "PRAGMA journal_mode",
                      f"ATTACH '{tmp_path}/new.db' AS x", "SELECT load_extension('x')", "BEGIN", f"VACUUM INTO '{tmp_path}/copy.db'",
                      "SELECT 1; DELETE FROM runs"):
        with pytest.raises((sqlite3.Error, sqlite3.Warning)):
            list(select(tmp_path, statement))
    assert path.read_bytes() == before and sorted(item.name for item in tmp_path.iterdir()) == [".runtime"]
    with pytest.raises(sqlite3.Error):
        list(select(tmp_path / "absent", "SELECT 1"))


# Negative tests.

def test_node_token_has_no_lateral_authority(program: Callable[..., Program]) -> None:
    """The token of a node opens that node. It does not open the hub or a different node."""
    one, two = daemon(program, "one", echo=ECHO), daemon(program, "two", echo=ECHO)
    box = hub(program, one=one, two=two)
    run = {"path": "echo/workflow.py"}
    assert box.token not in (one.token, two.token)
    for token in (one.token, two.token):
        for method, path in (("GET", "/api/nodes"), ("POST", "/api/nodes/two/runs"), ("POST", "/api/nodes/one/kill-all"), ("POST", "/api/kill-all")):
            assert send(box.port, token, method, path, run if method == "POST" else None).status == 401, path
    assert send(two.port, one.token, "POST", "/api/runs", run).status == 401
    assert send(two.port, box.token, "POST", "/api/runs", run).status == 401  # the hub token is not a node token
    assert two.send("GET", "/api/runs").data == [] and one.send("GET", "/api/runs").data == []
    assert not (one.root / ".runtime/HALT").exists() and not (two.root / ".runtime/HALT").exists()


def test_a_node_cannot_make_the_hub_act_on_a_different_node(program: Callable[..., Program], fake: Any) -> None:
    """Replies that name a different node, a redirect, and an address start no action."""
    peer = fake(lambda handler: handler.reply(b"[]"))
    rows = [{"node": "peer", "run_id": "x", "state": "RUNNING", "url": f"{peer.url}/api/kill-all", "action": "kill-all"}]
    bad = fake(lambda handler: handler.reply(json.dumps(rows).encode(), 307 if handler.command == "POST" else 200,
                                             Location=f"{peer.url}/api/kill-all", Content_Type="application/json"))
    box = hub(program, bad=bad.url, peer=peer.url)
    wait(lambda: bad.seen and peer.seen)
    assert box.send("POST", "/api/nodes/bad/kill-all", {}).status == 502
    assert all(method == "GET" for method, _, _ in peer.seen)


def test_sql_over_http_is_off_until_the_operator_permits_it(program: Callable[..., Program]) -> None:
    one = daemon(program, "one", echo=ECHO)
    box = hub(program, one=one)
    assert box.send("GET", "/api/ui").data == {"panels": [], "sql": False, "sign_out": False, "sessions": True}
    assert box.send("POST", "/api/sql", {"statement": "SELECT 1"}).status == 403
    box.stop()
    (box.config / "hub.toml").write_text(f'sql_root = "{one.root}"\n' + (box.config / "hub.toml").read_text())
    run_id = one.send("POST", "/api/runs", {"path": "echo/workflow.py", "vars": {}}).data["run_id"]
    wait(lambda: one.send("GET", f"/api/runs/{run_id}").data["state"] == "SUCCEEDED")
    box.start()
    many = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n{}) SELECT i FROM n"
    assert box.send("POST", "/api/sql", {"statement": "SELECT 1"}, auth="").status == 401
    assert box.send("POST", "/api/sql", {"statement": "SELECT state FROM runs"}).data == {"rows": [{"state": "SUCCEEDED"}]}
    for wrong in ("DELETE FROM runs", "ATTACH 'x' AS y", "PRAGMA user_version = 3", "SELECT 1; SELECT 2", "", many.format(" LIMIT 1001"),
                  "SELECT length(randomblob(90000000))", 7):
        assert box.send("POST", "/api/sql", {"statement": wrong}).status == 400, wrong
    start = time.monotonic()
    slow = "SELECT count(*) FROM (" + many.format("") + ")"
    assert box.send("POST", "/api/sql", {"statement": slow}).status == 400 and time.monotonic() - start < 15


def test_page_in_a_browser(program: Callable[..., Program]) -> None:
    """The test skips if this computer has no Node 22 or no Chrome."""
    two = daemon(program, "two", ask=ASK)
    one = program("one", "unop_daemon.server", "--root", ".", "--workspace", "lab=../lab")
    (one.home.parent / "lab").mkdir()
    one.start()
    box = program("hub", "unop_hub")
    (box.config / "look").mkdir()
    (box.config / "look/theme.css").write_text(":root { --accent: rgb(1, 2, 3); }")
    nodes = "".join(f'[nodes.{name}]\nurl = "http://127.0.0.1:{node.port}"\ntoken_ref = "file://{node.config}/daemon.token"\n'
                    for name, node in {"one": one, "two": two}.items())
    (box.config / "hub.toml").write_text(f'ui_dir = "look"\nsql_root = "{two.root}"\n{nodes}[nodes.off]\nurl = "{closed_port()}"\ntoken_ref = "env://FAKE"\n'
                                        f'[users.vera]\ntoken_ref = "file://{box.config}/vera.token"\nrole = "viewer"\n')
    (box.config / "vera.token").write_text("vera-0123456789-0123456789-0123456789")
    box.start()
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    result = subprocess.run([node, Path(__file__).parent / "page.mjs"], capture_output=True, text=True, timeout=120,
                            env=os.environ | {"UNOP_URL": f"http://127.0.0.1:{box.port}", "UNOP_TOKEN": box.token, "VERA_TOKEN": "vera-0123456789-0123456789-0123456789"})
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stderr


def test_reads_and_dry_run_of_a_daemon(program: Callable[..., Program]) -> None:
    one = daemon(program, "one", echo=ECHO, ask=ASK)
    box = hub(program, one=one)
    plan = box.send("GET", "/api/nodes/one/workflows/plan?path=ask/workflow.py")
    assert plan.status == 200 and plan.data == one.send("GET", "/api/workflows/plan?path=ask/workflow.py").data
    assert box.send("GET", "/api/nodes/one/plugins").data == one.send("GET", "/api/plugins").data
    assert box.send("GET", "/api/nodes/one/status").data == {"halted": False}
    body = {"path": "ask/workflow.py", "dry_run": True, "fixtures": {"agent *": {"output": "x"}}}
    done = box.send("POST", "/api/nodes/one/runs", body)
    assert done.status == 200 and done.data["dry_run"] is True and done.data["state"] == "SUCCEEDED"
    assert box.send("POST", "/api/nodes/one/runs", body | {"dry_run": "yes"}).status == 400
    assert one.send("GET", "/api/runs").data == [] and not (one.root / "notes").exists()
    assert box.send("GET", "/api/nodes/one/status", auth="").status == 401
    document = box.send("GET", "/api/openapi.json").data
    assert document["openapi"] == "3.1.0" and "/api/nodes/{node}/workflows/plan" in document["paths"]
    assert box.send("GET", "/api/openapi.json", auth="").status == 401
