"""Outbound nodes: a real hub, and real nodes that cannot open a port."""

import contextlib
import http.client
import json
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_hub import channel
from unop_hub.agent import allowed
from unop_hub.channel import OutboundNode, identify
from unop_hub.nodes import Config, HubError, Node, NodeError, NodeTable
from unop_hub.server import Server

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "{name}"
# tools = ["note"]
# ///
import asyncio
from pathlib import Path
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
    Path("notes").write_text(text)
    return text

@wf.step("work")
async def work(ctx):
    {body}
'''
FLOWS = {"echo": "return dict(ctx.vars)", "ask": 'return await ctx.agent.run("go", tools=["note"])',
         "slow": 'Path("started").touch(); await asyncio.sleep(60)'}
# The node program stops with code 99 if it listens. The audit event of a bind comes before each listen.
NO_PORT = ("import os, sys\n"
           "sys.addaudithook(lambda event, args: os._exit(99) if event == 'socket.bind' else None)\n"
           "from unop_hub.agent import main\nsys.exit(main(sys.argv[1:]))")
HUB_TOKEN = "operator-token-0123456789-0123456789-abc"


def token(name: str) -> str:
    return f"token-of-{name}-0123456789-0123456789-0123456789"


class Fleet:
    """One hub in this process, and one directory for each node."""

    def __init__(self, tmp: Path, *names: str, ttl_s: int = 300) -> None:
        self.tmp = tmp
        self.programs: dict[str, subprocess.Popen[str]] = {}
        nodes = []
        for name in names:
            file = tmp / f"{name}.token"
            file.write_text(token(name) + "\n")
            nodes.append(OutboundNode(name, NodeTable(mode="outbound", token_ref=f"file://{file}", command_ttl_s=ttl_s)))
            (tmp / name / "home/.config/unop").mkdir(parents=True)
            (tmp / name / "home/.config/unop/policy.toml").write_text('tools = ["note"]\n')
            for flow, body in FLOWS.items():
                (tmp / name / "work" / flow).mkdir(parents=True)
                (tmp / name / "work" / flow / "workflow.py").write_text(FLOW.format(name=flow, body=body))
        self.server = Server(0, nodes, HUB_TOKEN, Config(allowed_hosts=["hub.example.com"]))
        self.port = self.server.port
        self.nodes: dict[str, OutboundNode] = {node.name: node for node in nodes}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def start(self, name: str, *local: str) -> subprocess.Popen[str]:
        env = {"HOME": str(self.tmp / name / "home"), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(path for path in sys.path if path)}
        arguments = local or ("--root", str(self.tmp / name / "work"))
        self.programs[name] = subprocess.Popen(
            [sys.executable, "-c", NO_PORT, "--hub", f"http://127.0.0.1:{self.port}", "--token-ref", f"file://{self.tmp / name}.token",
             *arguments], env=env, text=True, stderr=subprocess.PIPE)
        wait(lambda: self.nodes[name].status()["reachable"])
        return self.programs[name]

    def stop(self, name: str, number: int = signal.SIGTERM) -> str:
        program = self.programs.pop(name)
        program.send_signal(number)
        error = program.communicate(timeout=20)[1]
        assert program.returncode in (0, -number), (program.returncode, error)
        return str(error)

    def send(self, method: str, path: str, body: Any = None, *, auth: str = HUB_TOKEN, **headers: str) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=50)
        connection.request(method, path, None if body is None else json.dumps(body).encode(), {"Authorization": f"Bearer {auth}"} | headers)
        reply = connection.getresponse()
        data = reply.read()
        connection.close()
        return reply.status, json.loads(data)

    def close(self) -> None:
        for name in list(self.programs):
            self.programs[name].kill()
            self.programs[name].communicate()
        for node in self.nodes.values():
            node.close()
        self.server.shutdown()
        self.server.server_close()
        self.server.gate.close()


def wait[T](condition: Callable[[], T], seconds: float = 25) -> T:
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "timeout"
        time.sleep(0.05)
    return value


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Fleet]]:
    (tmp_path / ".config/unop").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))  # the hub of this process keeps its sessions there
    made: list[Fleet] = []

    def make(*names: str, **options: Any) -> Fleet:
        made.append(Fleet(tmp_path, *names, **options))
        return made[-1]

    yield make
    for item in made:
        item.close()


def listening(pid: int) -> str:
    return subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN"], capture_output=True, text=True).stdout


def test_dispatch_approval_steer_and_kill_all_without_an_inbound_port(fleet: Any) -> None:
    hub = fleet("one", "two")
    programs = [hub.start(name) for name in ("one", "two")]
    status, run = hub.send("POST", "/api/nodes/one/runs", {"path": "echo/workflow.py", "vars": {"team": "ops"}})
    assert status == 202 and run["run_id"]
    done = wait(lambda: (row := hub.send("GET", f"/api/nodes/one/runs/{run['run_id']}")[1])["state"] == "SUCCEEDED" and row)
    assert done["output"] == {"team": "ops"} and done["node"] == "one"
    ask = hub.send("POST", "/api/nodes/two/runs", {"path": "ask/workflow.py"})[1]["run_id"]
    [item] = wait(lambda: hub.send("GET", "/api/approvals")[1])
    assert (item["node"], item["run_id"]) == ("two", ask)
    assert hub.send("POST", f"/api/nodes/one/approvals/{item['approval_id']}", {"grant": True})[0] == 404  # a different node
    assert hub.send("POST", f"/api/nodes/two/runs/{ask}/steer", {"message": "Be short."})[0] == 202
    assert hub.send("POST", f"/api/nodes/two/approvals/{item['approval_id']}", {"grant": True})[0] == 202
    wait(lambda: {row["run_id"]: row["state"] for row in hub.send("GET", "/api/runs")[1]}.get(ask) == "SUCCEEDED")
    assert (hub.tmp / "two/work/notes").read_text() == "hi" and not (hub.tmp / "one/work/notes").exists()
    answer = hub.send("GET", "/api/query?duration=1&group_by=node")[1]
    assert answer["complete"] and [(row["group"], row["duration_s"]["known"]) for row in answer["rows"]] == [("one", 1), ("two", 1)]

    config = hub.tmp / "cli/.config/unop"
    config.mkdir(parents=True)
    (config / "hub.toml").write_text("".join(f'[nodes.{name}]\nmode = "outbound"\ntoken_ref = "env://X"\n' for name in hub.nodes))
    (config / "hub.token").write_text(HUB_TOKEN)
    env = {"HOME": str(hub.tmp / "cli"), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(path for path in sys.path if path)}
    command = [sys.executable, "-m", "unop_hub", "--port"]
    done = subprocess.run([*command, str(hub.port), "query", "--group-by", "node"], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and len(json.loads(done.stdout)["rows"]) == 2, done.stderr
    done = subprocess.run([*command, str(hub.port), "query", "--node", "absent"], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and "no such node" in done.stderr
    done = subprocess.run([*command, "9", "query"], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and "Start unop-hub" in done.stderr

    slow = hub.send("POST", "/api/nodes/one/runs", {"path": "slow/workflow.py"})[1]["run_id"]
    wait((hub.tmp / "one/work/started").exists)
    if shutil.which("lsof"):
        assert [listening(program.pid) for program in programs] == ["", ""]
    status, stopped = hub.send("POST", "/api/kill-all", {})
    assert status == 200 and stopped["all_stopped"] and len(stopped["nodes"]) == 2
    wait(lambda: hub.send("GET", f"/api/nodes/one/runs/{slow}")[1]["state"] == "FAILED")
    assert all((hub.tmp / name / "work/.runtime/HALT").exists() for name in ("one", "two"))
    wait(lambda: all(node["halted"] for node in hub.send("GET", "/api/nodes")[1]))
    errors = hub.stop("one") + hub.stop("two")  # a bind gives exit code 99
    assert errors.count("connected") == 2
    assert not any(token(name) in errors for name in ("one", "two"))


def test_a_node_token_opens_only_its_own_channel(fleet: Any) -> None:
    hub = fleet("one", "two")
    one = token("one")
    for method, path in (("GET", "/api/nodes"), ("GET", "/api/runs"), ("GET", "/api/approvals"), ("GET", "/api/query"),
                         ("GET", "/api/nodes/two/runs/x"), ("POST", "/api/kill-all"), ("POST", "/api/nodes/two/runs"),
                         ("POST", "/api/nodes/one/kill-all"), ("POST", "/api/nodes/two/approvals/x")):
        assert hub.send(method, path, {} if method == "POST" else None, auth=one)[0] == 401, path
    here = {"Origin": f"http://127.0.0.1:{hub.port}"}
    assert hub.send("POST", "/login", {"token": one}, **here)[0] == 401
    for action in ("poll", "report", "result"):
        for wrong in ("", "x", HUB_TOKEN, one[:-1], token("three")):
            assert hub.send("POST", f"/node/{action}", {}, auth=wrong)[0] == 401, action
        assert hub.send("POST", f"/node/{action}", {}, auth=one, **here)[0] == 403
        assert hub.send("GET", f"/node/{action}", auth=one)[0] == 404
    assert hub.send("POST", "/node/runs", {"node": "two"}, auth=one)[0] == 404

    # The poll of one node never shows an action of the other node, and one node cannot answer for the other.
    caller: list[Any] = []
    hub.nodes["two"].take(lambda: False, 0)
    thread = threading.Thread(target=lambda: caller.append(hub.send("POST", "/api/nodes/two/rearm", {})))
    thread.start()
    wait(lambda: hub.nodes["two"].status()["queued"])
    assert hub.nodes["one"].take(lambda: False, 0) == []
    [command] = hub.send("POST", "/node/poll", {"node": "one"}, auth=token("two"))[1]["commands"]
    result = {"id": command["id"], "status": 200, "value": {"message": token("two")}}
    assert hub.send("POST", "/node/result", result, auth=one) == (200, {"ok": False})
    assert hub.send("POST", "/node/result", result | {"status": "200"}, auth=token("two"))[0] == 400
    assert hub.send("POST", "/node/result", result, auth=token("two")) == (200, {"ok": True})
    thread.join(10)
    assert caller == [(200, {"message": "[REDACTED]"})]
    assert hub.send("POST", "/node/report", {"runs": [{"node": "two"}], "approvals": []}, auth=one)[0] == 502
    assert hub.nodes["two"].runs == hub.nodes["one"].runs == []


def test_a_proxy_name_opens_the_node_addresses_only(fleet: Any) -> None:
    hub = fleet("one")
    report = {"workspaces": [{"name": "default", "default": True, "halted": False, "runs": [], "approvals": []}]}
    assert hub.send("POST", "/node/report", report, auth=token("one"), Host="hub.example.com")[0] == 200
    assert hub.send("POST", "/node/report", report, auth=token("one"), Host="evil.example")[0] == 421
    assert hub.send("GET", "/api/nodes", Host="hub.example.com")[0] == 421
    assert hub.send("POST", "/login", {"token": HUB_TOKEN}, Host="hub.example.com", Origin="http://hub.example.com")[0] == 421


def test_expired_actions_are_dropped_when_the_node_comes_back(fleet: Any) -> None:
    hub = fleet("one", ttl_s=2)
    status, value = hub.send("POST", "/api/nodes/one/runs", {"path": "echo/workflow.py"})
    assert status == 502 and "offline" in value["error"] and "does not know" in value["error"]
    assert hub.send("GET", "/api/nodes")[1][0] | {"last_answer": None} == {
        "name": "one", "kind": "server", "hub": None, "mode": "outbound", "url": "", "reachable": False, "error": "the node is offline: it does not call the hub",
        "last_answer": None, "halted": False, "workspaces": [], "runs": 0, "approvals": 0, "queued": 1, "expired": 0}
    time.sleep(2.1)
    hub.start("one")
    hub.send("POST", "/api/nodes/one/runs", {"path": "echo/workflow.py", "vars": {"second": 1}})
    [run] = wait(lambda: hub.send("GET", "/api/runs")[1])  # only the second action started
    assert wait(lambda: hub.send("GET", f"/api/nodes/one/runs/{run['run_id']}")[1]["output"]) == {"second": 1}
    assert hub.send("GET", "/api/nodes")[1][0]["expired"] == 1


def test_a_stop_reaches_a_node_that_comes_back_in_time(fleet: Any) -> None:
    hub = fleet("one")
    assert hub.send("POST", "/api/nodes/one/rearm", {})[0] == 502
    status, value = hub.send("POST", "/api/kill-all", {})
    assert status == 207 and value["nodes"][0]["stopped"] is None
    assert hub.send("GET", "/api/nodes")[1][0]["queued"] == 1  # the older rearm is gone
    hub.start("one")
    wait((hub.tmp / "one/work/.runtime/HALT").exists)
    wait(lambda: hub.send("GET", "/api/nodes")[1][0]["halted"])
    run = hub.send("POST", "/api/nodes/one/runs", {"path": "echo/workflow.py"})[1]
    assert run["state"] == "REFUSED" and "closed this workspace" in run["error"]


def test_a_lost_node_is_offline_and_a_restart_continues(fleet: Any) -> None:
    hub = fleet("one")
    hub.start("one")
    hub.stop("one", signal.SIGKILL)
    begin = time.monotonic()
    status, value = hub.send("POST", "/api/nodes/one/runs", {"path": "echo/workflow.py"})  # the hub sees the closed poll
    assert status == 502 and "waits in the queue" in value["error"] and time.monotonic() - begin < 5
    assert not hub.nodes["one"].status()["reachable"]
    hub.start("one")
    assert wait(lambda: hub.send("GET", "/api/runs")[1])[0]["workflow"] == "echo"  # it gets the action one time
    time.sleep(1)
    assert len(hub.send("GET", "/api/runs")[1]) == 1


def test_a_node_with_a_daemon(fleet: Any) -> None:
    hub = fleet("one")
    env = {"HOME": str(hub.tmp / "one/home"), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(path for path in sys.path if path)}
    daemon = subprocess.Popen([sys.executable, "-m", "unop_daemon.server", "--port", "0"], cwd=hub.tmp / "one/work", env=env,
                              text=True, stderr=subprocess.PIPE)
    try:
        assert daemon.stderr
        url = re.search(r"http://[\d.:]+", daemon.stderr.readline())
        assert url
        hub.start("one", "--daemon", url[0])
        run = hub.send("POST", "/api/nodes/one/runs", {"path": "echo/workflow.py"})[1]["run_id"]
        wait(lambda: hub.send("GET", f"/api/nodes/one/runs/{run}")[1]["state"] == "SUCCEEDED")
        assert hub.send("GET", "/api/query?duration=1")[1]["rows"][0]["duration_s"]["known"] == 1
        assert hub.send("GET", "/api/nodes/one/workflows")[0] == 200
    finally:
        daemon.terminate()
        daemon.communicate(timeout=20)
    wait(lambda: "does not answer" in str(hub.nodes["one"].status()["error"]))
    assert "daemon.token" not in hub.stop("one")


def test_workspaces_of_a_node_without_a_port(fleet: Any) -> None:
    hub = fleet("one")
    shutil.copytree(hub.tmp / "one/work", hub.tmp / "one/lab")
    program = hub.start("one", "--root", str(hub.tmp / "one/work"), "--workspace", f"lab={hub.tmp / 'one/lab'}")
    assert not listening(program.pid)
    lab = "/api/nodes/one/workspaces/lab"
    run = hub.send("POST", f"{lab}/runs", {"path": "slow/workflow.py"})[1]["run_id"]
    other = hub.send("POST", "/api/nodes/one/runs", {"path": "slow/workflow.py"})[1]["run_id"]
    wait(lambda: (hub.tmp / "one/lab/started").exists() and (hub.tmp / "one/work/started").exists())
    assert hub.send("POST", f"{lab}/runs/{run}/steer", {"message": "stop soon"})[0] == 202
    assert hub.send("POST", f"{lab}/kill-all", {})[0] == 200
    wait(lambda: hub.send("GET", f"{lab}/runs/{run}")[1]["state"] == "FAILED")
    assert hub.send("GET", f"/api/nodes/one/runs/{other}")[1]["state"] == "RUNNING"
    assert (hub.tmp / "one/lab/.runtime/HALT").exists() and not (hub.tmp / "one/work/.runtime/HALT").exists()
    assert hub.send("GET", "/api/query?workspace=lab&duration=1")[1]["rows"][0]["duration_s"]["known"] == 1
    assert hub.send("POST", f"{lab}/rearm", {})[0] == 200 and hub.send("POST", "/api/kill-all", {})[0] == 200
    assert (hub.tmp / "one/lab/.runtime/HALT").exists() and (hub.tmp / "one/work/.runtime/HALT").exists()


# Units.

def test_a_stop_of_one_workspace_keeps_the_actions_of_the_others(tmp_path: Path) -> None:
    one = node(tmp_path)
    for path in ("/api/rearm", "/api/workspaces/a/rearm", "/api/workspaces/b/rearm", "/api/workspaces/a/kill-all"):
        with pytest.raises(NodeError):
            one.call("POST", path, {}, seconds=0)
    assert [item["path"] for item in one.take(lambda: False, 0)] == ["/api/rearm", "/api/workspaces/b/rearm", "/api/workspaces/a/kill-all"]


def test_the_node_does_only_known_requests() -> None:
    assert allowed("GET", "/api/runs?limit=500", None) is None
    assert allowed("GET", "/api/workflows/plan?path=a%2Fworkflow.py", None) is None  # it executes no workflow
    for path in ("/api/workspaces", "/api/plugins", "/api/workspaces/a/workflows/plan?path=x", "/api/workspaces/a/runs/b/events", "/api/workspaces/a/events?after=0"):
        assert allowed("GET", path, None) is None
    assert allowed("POST", "/api/workspaces/a/kill-all", {"x": 1}) == {} == allowed("POST", "/api/workspaces/kill-all", {})
    assert allowed("POST", "/api/runs", {"path": "a", "accept": True}) == {"path": "a"}
    for method, path in (("GET", "/api/workflows/plan?path=x&y=1"), ("GET", "/api/workflows/plan"), ("GET", "/api/workspaces/a/plugins"), ("GET", "/login"), ("GET", "/api/runs/../../x"), ("POST", "/hooks/deploy"),
                         ("POST", "/login"), ("POST", "/api/runs/a/accept"), ("DELETE", "/api/runs"), ("POST", "http://169.254.169.254/"),
                         ("GET", "/api/runs/a\r\nX: 1"), ("POST", "/node/poll"), ("GET", "/api/workspaces/../runs/a"), ("GET", "/api/workspaces/a"),
                         ("GET", "/api/workspaces/a/workspaces/b/status"), ("POST", "/api/workspaces/a/login")):
        with pytest.raises(LookupError):
            allowed(method, path, {})


def node(tmp_path: Path, name: str = "one", value: str | None = None, **table: Any) -> OutboundNode:
    file = tmp_path / f"{name}.token"
    file.write_text(token(name) if value is None else value)
    return OutboundNode(name, NodeTable(mode="outbound", token_ref=f"file://{file}", **table))


def test_shared_weak_and_operator_tokens_identify_no_node(tmp_path: Path) -> None:
    one, two = node(tmp_path), node(tmp_path, "two")
    assert identify([one, two], token("one"), HUB_TOKEN) is one
    assert identify([one, node(tmp_path, "copy", token("one"))], token("one"), HUB_TOKEN) is None
    assert identify([node(tmp_path, "weak", "short")], "short", HUB_TOKEN) is None
    assert identify([node(tmp_path, "operator", HUB_TOKEN)], HUB_TOKEN, HUB_TOKEN) is None
    direct = Node("direct", NodeTable(url="https://a.example", token_ref=one._ref))
    assert identify([direct], token("one"), HUB_TOKEN) is None
    with pytest.raises(HubError, match="no url"):
        node(tmp_path, url="https://a.example")


def test_the_queue_has_a_limit_and_a_lost_poll_takes_nothing(tmp_path: Path) -> None:
    one = node(tmp_path)
    for _ in range(channel.MAX_QUEUE):
        with pytest.raises(NodeError, match="offline"):
            one.call("POST", "/api/rearm", {})
    with pytest.raises(NodeError, match="full"):
        one.call("POST", "/api/rearm", {})
    assert one.take(lambda: True, 0) == [] and one.status()["queued"] == channel.MAX_QUEUE and not one.online
    with pytest.raises(NodeError, match="offline"):
        one.call("POST", "/api/kill-all", {})  # a stop always has a place
    assert [command["path"] for command in one.take(lambda: False, 0)] == ["/api/kill-all"]
    assert one.take(lambda: False, 0) == []  # at most one time


def test_a_newer_poll_ends_the_older_one(tmp_path: Path) -> None:
    one, ended = node(tmp_path), []
    thread = threading.Thread(target=lambda: ended.append(one.take(lambda: False, 20)))
    thread.start()
    wait(lambda: one.online)
    assert one.take(lambda: False, 0) == []
    thread.join(2)
    assert ended == [[]]


@pytest.mark.parametrize("module", ["unop_hub.server", "unop_daemon.server"])
def test_a_stop_signal_during_a_new_connection_is_not_lost(tmp_path: Path, module: str) -> None:
    code = ("import os, signal, socketserver, sys, time\n"
            "real = socketserver.ThreadingMixIn.process_request\n"
            "def process_request(*args):\n    real(*args); time.sleep(0.3); os.kill(os.getpid(), signal.SIGTERM); time.sleep(0.3)\n"
            "socketserver.ThreadingMixIn.process_request = process_request\n"
            f"from {module} import main\nsys.exit(main(['--port', '0']))")
    (tmp_path / ".config/unop").mkdir(parents=True)
    (tmp_path / ".config/unop/hub.toml").write_text('[nodes.one]\nmode = "outbound"\ntoken_ref = "env://ABSENT"\n')
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONPATH": ":".join(path for path in sys.path if path)}
    process = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, env=env, text=True, stderr=subprocess.PIPE)
    try:
        assert process.stderr and (port := re.search(r":(\d+)/", process.stderr.readline()))
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", int(port[1]))) as client:
            client.sendall(b"GET /login HTTP/1.0\r\n\r\n")
            client.recv(100)
        assert process.wait(10) == 0
    finally:
        process.kill()
        process.communicate()


def test_plan_plugins_status_and_dry_run_of_a_node(fleet: Any) -> None:
    """Without an inbound port, and with a workspace that has a name."""
    hub = fleet("one")
    other = hub.tmp / "other"
    (other / "echo").mkdir(parents=True)
    (other / "echo/workflow.py").write_text(FLOW.format(name="far", body=FLOWS["echo"]))
    hub.start("one", "--root", str(hub.tmp / "one/work"), "--workspace", f"other={other}")
    for base, name in (("", "echo"), ("/workspaces/other", "far"), ("/workspaces/default", "echo")):
        status, plan = hub.send("GET", f"/api/nodes/one{base}/workflows/plan?path=echo%2Fworkflow.py")
        assert status == 200 and plan["workflow"] == name and not plan["problems"]
        assert hub.send("GET", f"/api/nodes/one{base}/status") == (200, {"halted": False})
        status, done = hub.send("POST", f"/api/nodes/one{base}/runs", {"path": "echo/workflow.py", "vars": {"a": 1}, "dry_run": True})
        assert status == 200 and (done["state"], done["output"], done["dry_run"]) == ("SUCCEEDED", {"a": 1}, True)
    assert not (hub.tmp / "one/work/.runtime/journal.db").exists() and not (other / ".runtime").exists()
    status, plugins = hub.send("GET", "/api/nodes/one/plugins")
    assert status == 200 and all(row["name"] and isinstance(row["provides"], list) for row in plugins) and plugins
    status, reply = hub.send("GET", "/api/nodes/one/workflows/plan?path=../secret.py")
    assert status == 404 and "no such workflow" in reply["error"]
    assert hub.send("GET", "/api/nodes/absent/status")[0] == 404 and hub.send("GET", "/api/nodes/one/workspaces/other/plugins")[0] == 404
