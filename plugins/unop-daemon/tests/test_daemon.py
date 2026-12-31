"""Black-box tests: a real daemon process, a private HOME, and the real unop command."""

import hashlib
import hmac
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest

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
    with open("notes", "a") as file:
        file.write(text)
    return text

@wf.step("work")
async def work(ctx):
    {body}
'''
ECHO = 'return dict(ctx.vars)'
ASK = 'return await ctx.agent.run("go", tools=["note"])'
SLOW = 'Path("started").touch(); await asyncio.sleep(60)'
SECRET = "hook-s3cret-value"


class Reply(NamedTuple):
    status: int
    data: Any
    headers: Any


class Box:
    def __init__(self, tmp: Path) -> None:
        self.home, self.root = tmp / "home", tmp / "work"
        self.config = self.home / ".config/unop"
        self.config.mkdir(parents=True)
        self.root.mkdir()
        self.policy = self.config / "policy.toml"
        self.policy.write_text('tools = ["note"]\n')
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "HOOK_SECRET": SECRET,
                    "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
        self.process: subprocess.Popen[str] | None = None
        self.port = 0
        self.arguments: tuple[str, ...] = ()
        self.program = "unop_daemon.server"

    def write(self, name: str, body: str, root: Path | None = None) -> None:
        path = (root or self.root) / name / "workflow.py"
        path.parent.mkdir(parents=True)
        path.write_text(FLOW.format(name=name.replace("/", "-"), body=body))

    def popen(self) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-c", f"import sys; from {self.program} import main; sys.exit(main())", *(self.arguments or ("--root", str(self.root))), "--port", "0"],
                                env=self.env, cwd=self.home, text=True, stderr=subprocess.PIPE)

    def start(self) -> None:
        self.process = self.popen()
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
        return (self.config / "daemon.token").read_text().strip()

    def send(self, method: str, path: str, body: Any = None, **headers: str) -> Reply:
        """Without an Authorization header, send the token. auth="" sends none."""
        auth = headers.pop("auth", f"Bearer {self.token}")
        sent = {key.replace("_", "-"): value for key, value in headers.items()} | ({"Authorization": auth} if auth else {})
        raw = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request(method, path, raw, sent)
        reply = connection.getresponse()
        data = reply.read()
        connection.close()
        json_ = reply.headers["Content-Type"] == "application/json"
        return Reply(reply.status, json.loads(data) if json_ else data, reply.headers)

    def run(self, path: str, **values: Any) -> str:
        reply = self.send("POST", "/api/runs", {"path": path, "vars": values})
        assert reply.status == 202 and reply.data["run_id"], reply
        return str(reply.data["run_id"])

    def until(self, run_id: str, *states: str) -> Any:
        return wait(lambda: (run := self.send("GET", f"/api/runs/{run_id}").data)["state"] in states and run)

    def hook(self, body: bytes, *, stamp: int | None = None, secret: str = SECRET, name: str = "echo") -> Reply:
        text = str(int(time.time()) if stamp is None else stamp)
        mac = hmac.new(secret.encode(), text.encode() + b"." + body, hashlib.sha256).hexdigest()
        return self.send("POST", f"/hooks/{name}", body, auth="", X_Unop_Timestamp=text, X_Unop_Signature=f"sha256={mac}")


def declare(box: Box, name: str, table: str, root: Path | None = None, *, accept: bool = True) -> Path:
    """Write a workflow with a [webhook] table."""
    box.write(name, ECHO, root)
    path = (root or box.root) / name / "workflow.py"
    path.write_text(path.read_text().replace('# tools = ["note"]\n', '# tools = ["note"]\n# [tool.unop.webhook]\n' + "".join(f"# {line}\n" for line in table.splitlines())))
    if accept:
        accepted(box, path)
    return path


def accepted(box: Box, path: Path) -> None:
    """What a person does with 'unop check --accept' in a terminal."""
    code = ("import sys, pathlib\nfrom unop import manifest, policy\nm = manifest.load(pathlib.Path(sys.argv[1]))\n"
            "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))")
    subprocess.run([sys.executable, "-c", code, str(path)], env=box.env, check=True, timeout=30)


ON = 'enabled = true\nsecret_ref = "env://HOOK_SECRET"'


def wait[T](condition: Callable[[], T], seconds: float = 20) -> T:
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < deadline, "timeout"
        time.sleep(0.05)
    return value


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    box = Box(tmp_path)
    yield box
    box.stop()


def test_workflows_plan_and_run(box: Box) -> None:
    box.write("echo", ECHO)
    box.write(".hidden/x", ECHO)
    (box.root / "helper.py").write_text("raise SystemExit('never executed')")
    (box.root / "bad.py").write_text("# /// script\n# [tool.unop]\n# name = \n# ///\n")
    (box.root / "json.py").write_text("raise SystemExit('shadow')")
    box.start()
    good, bad = sorted(box.send("GET", "/api/workflows").data, key=lambda item: "error" in item)
    assert good == {"name": "echo", "path": "echo/workflow.py", "steps": ["work"]} and bad["path"] == "bad.py"
    assert box.send("GET", "/api/runs").data == []
    assert box.send("GET", "/api/workflows/plan?path=echo/workflow.py").data["steps"] == ["work"]
    run_id = box.run("echo/workflow.py", team="ops", number=1)
    run = box.until(run_id, "SUCCEEDED")
    assert run["output"] == {"team": "ops", "number": 1} and run["steps"][0]["step"] == "work" and run["error"] is None
    listed = box.send("GET", "/api/runs?limit=1").data
    assert [(row["run_id"], row["workflow"], row["state"]) for row in listed] == [(run_id, "echo", "SUCCEEDED")]
    fork = box.send("POST", f"/api/runs/{run_id}/fork", {"from": "work"}).data["run_id"]
    assert fork != run_id and box.until(fork, "SUCCEEDED")["output"] == {"team": "ops", "number": 1}
    assert box.send("POST", f"/api/runs/{run_id}/rollback", {}).data["state"] in ("ROLLING_BACK", "ROLLED_BACK")
    box.until(run_id, "ROLLED_BACK")


@pytest.mark.parametrize("grant, state, notes", [(True, "SUCCEEDED", "hi"), (False, "FAILED", None)])
def test_decision_continues_the_run(box: Box, grant: bool, state: str, notes: str | None) -> None:
    box.write("ask", ASK)
    box.start()
    run_id = box.run("ask/workflow.py")
    [approval] = box.until(run_id, "WAITING_APPROVAL")["approvals"]
    assert approval["request"]["target"] == "note" and not (box.root / "notes").exists()
    address = f"/api/approvals/{approval['approval_id']}"
    assert box.send("POST", address, {"grant": "yes"}).status == 400
    assert box.send("POST", address, {"grant": grant}).status == 202
    run = box.until(run_id, state)
    assert (box.root / "notes").exists() == bool(notes) and any(call["risk"] == "mutate" for call in run["steps"][0]["calls"])
    assert box.send("POST", address, {"grant": True}).status == 409


def test_a_new_workflow_from_a_template(box: Box) -> None:
    box.start()
    names = [row["name"] for row in box.send("GET", "/api/templates").data]
    assert names[0] == "minimal" and "quorum-approval" in names
    made = box.send("POST", "/api/workflows", {"name": "my-pay", "template": "quorum-approval"})
    assert made.status == 201 and made.data["path"] == "my-pay/workflow.py" and (box.root / "my-pay/fixtures.json").exists()
    plan = box.send("GET", "/api/workflows/plan?path=my-pay/workflow.py").data
    words = {part["title"]: part["lines"] for part in plan["summary"]}
    assert words["It can reach"] == ["the web service payments.example.com (connection payments)"]
    assert words["It can change"] == ["Send data to the web service payments.example.com (POST https://payments.example.com/v1/payments/.../release): asks a person first, cannot be undone"]
    assert words["Who approves"] == ["One person answers yes or no."]
    assert box.send("POST", "/api/runs", {"path": "my-pay/workflow.py"}).data["state"] == "NOT_ACCEPTED"
    for body, status in (({"name": "my-pay", "template": "minimal"}, 409), ({"name": "../x", "template": "minimal"}, 409), ({"name": "x\n", "template": "minimal"}, 409),
                         ({"name": "--help", "template": "minimal"}, 409), ({"name": "x", "template": "../skills"}, 404), ({}, 409)):
        assert box.send("POST", "/api/workflows", body).status == status, body
    assert sorted(path.name for path in box.root.iterdir() if path.name != ".runtime") == ["my-pay"]


def test_the_gates_of_a_composed_approval(box: Box) -> None:
    pytest.importorskip("unop_gates")
    box.policy.write_text('tools = ["note"]\napproval = "compose"\n[plugins.compose]\nquorum = { required = 2, drivers = ["terminal", "terminal"] }\n')
    box.write("ask", ASK)
    box.start()
    run_id = box.run("ask/workflow.py")
    box.until(run_id, "WAITING_APPROVAL")
    [row] = box.send("GET", "/api/approvals").data
    assert row["says"] == "Use the tool note" and row["gates"]["open"] == ["terminal", "terminal#2"] and row["gates"]["votes"] == []
    address = f"/api/approvals/{row['approval_id']}"
    first = box.send("POST", address, {"grant": True})
    assert first.status == 202 and first.data["state"] == "WAITING_APPROVAL"
    [row] = box.send("GET", f"/api/runs/{run_id}").data["approvals"]
    assert "1 of 2 distinct principals approved" in row["gates"]["progress"][0] and row["gates"]["open"] == ["terminal#2"] and row["gates"]["votes"][0]["granted"] is True
    again = box.send("POST", address, {"grant": True})  # the same person
    assert again.status == 409 and "already answered" in again.data["error"] and not (box.root / "notes").exists()
    assert box.send("POST", address, {"grant": False}).status == 202 and box.until(run_id, "FAILED")
    box.policy.write_text('tools = ["note"]\napproval = "compose"\n[plugins.compose]\nquorum = 1\n')
    assert box.send("GET", "/api/approvals").status == 200


def test_one_approver_cannot_vote_two_times_with_as(box: Box) -> None:
    """as is for a hub, which has the token of the server. Another user could add a name to the own name, and count as two persons."""
    pytest.importorskip("unop_gates")
    pytest.importorskip("unop_access")
    box.policy.write_text('tools = ["note"]\napproval = "compose"\n[plugins.compose]\ntrust_as = true\nquorum = { required = 2, drivers = ["terminal", "terminal"] }\n')
    box.config.joinpath("daemon.toml").write_text("".join(f'[users.{name}]\ntoken_ref = "env://{name.upper()}"\nrole = "{role}"\n'
                                                          for name, role in (("alice", "approver"), ("olaf", "operator"), ("vera", "viewer"))))
    tokens = {name: f"token-of-{name}-0123456789-0123456789" for name in ("alice", "olaf", "vera")}
    box.env |= {name.upper(): token for name, token in tokens.items()}
    box.write("ask", ASK)
    box.start()
    run_id = box.run("ask/workflow.py")
    box.until(run_id, "WAITING_APPROVAL")
    [row] = box.send("GET", "/api/approvals").data
    address = f"/api/approvals/{row['approval_id']}"

    def send(name: str, address: str, **body: Any) -> Reply:
        return box.send("POST", address, body, auth=f"Bearer {tokens[name]}")

    assert send("alice", address, grant=True).status == 202
    for behalf in ("bob", "alice", ""):
        assert send("alice", address, grant=True, **{"as": behalf}).status == 403
    assert send("olaf", "/api/runs", path="ask/workflow.py", **{"as": "bob"}).status == send("vera", address, grant=True, **{"as": "bob"}).status == 403
    assert send("alice", address, grant=True).status == 409  # the same person
    [row] = box.send("GET", f"/api/runs/{run_id}").data["approvals"]
    assert [vote["principal"].partition(" ")[0] for vote in row["gates"]["votes"]] == ["alice"] and not (box.root / "notes").exists()
    assert box.send("POST", address, {"grant": True, "as": "bob"}).status == 202 and box.until(run_id, "SUCCEEDED")  # a hub, with the token of the server


def test_daemon_cannot_accept_a_workflow(box: Box) -> None:
    box.policy.unlink()
    box.write("echo", ECHO)
    box.start()
    reply = box.send("POST", "/api/runs", {"path": "echo/workflow.py"})
    assert reply.data["state"] == "NOT_ACCEPTED" and reply.data["run_id"] is None
    assert reply.data["command"].startswith("unop check ")
    assert not (box.config / "accepted.jsonl").exists() and box.send("GET", "/api/runs").data == []


def test_same_runs_get_different_ids(box: Box) -> None:
    box.write("echo", ECHO)
    box.start()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(3) as pool:
        ids = list(pool.map(lambda _: box.run("echo/workflow.py"), range(3)))
    assert len(set(ids)) == 3
    for run_id in ids:
        box.until(run_id, "SUCCEEDED")


@pytest.mark.parametrize("path", ["../outside.py", "/etc/passwd", "echo/../echo/workflow.py", "link/workflow.py", "none.py", None, 1])
def test_only_discovered_workflows_run(box: Box, path: Any) -> None:
    box.write("echo", ECHO)
    outside = box.home / "outside.py"
    outside.write_text(FLOW.format(name="out", body=ECHO))
    (box.root / "link").mkdir()
    (box.root / "link/workflow.py").symlink_to(outside)
    box.start()
    assert box.send("POST", "/api/runs", {"path": path}).status == 404


def test_authentication(box: Box) -> None:
    box.write("echo", ECHO)
    box.start()
    here = f"http://127.0.0.1:{box.port}"
    assert (box.config / "daemon.token").stat().st_mode & 0o777 == 0o600
    for auth in ("", "Bearer wrong", "Bearer é", f"Basic {box.token}"):
        assert box.send("GET", "/api/runs", auth=auth).status == 401
    assert box.send("GET", f"/api/runs?token={box.token}", auth="").status == 401
    assert box.send("POST", "/login", {"token": "wrong"}, auth="", Origin=here).status == 401
    assert box.send("POST", "/login", {"token": box.token}, auth="").status == 403
    login = box.send("POST", "/login", {"token": box.token}, auth="", Origin=here)
    header = login.headers["Set-Cookie"]
    assert "HttpOnly" in header and "SameSite=Strict" in header and box.token not in header
    cookie = header.split(";")[0]
    assert box.send("GET", "/api/runs", auth="", Cookie=cookie).status == 200
    run = {"path": "echo/workflow.py"}
    assert box.send("POST", "/api/runs", run, auth="", Cookie=cookie).status == 403  # no Origin
    for origin in ("https://evil.example", "null", f"http://localhost:{box.port + 1}"):
        assert box.send("POST", "/api/runs", run, auth="", Cookie=cookie, Origin=origin).status == 403
    assert box.send("POST", "/api/runs", run, auth="", Cookie=cookie, Origin=here).status == 202


def test_the_address_of_ipv6(box: Box) -> None:
    (box.config / "daemon.toml").write_text('host = "::1"\n')
    process = box.popen()
    try:
        assert process.stderr
        line = process.stderr.readline()
        assert "http://[::1]:" in line, line
        port = int(line.rsplit(":", 1)[1].split("/")[0])
        connection = http.client.HTTPConnection("::1", port, timeout=30)  # it sends Host: [::1]:PORT, as a browser does
        connection.request("GET", "/login")
        assert connection.getresponse().status == 200
        connection.close()
    finally:
        process.terminate()
        process.communicate(timeout=20)


def test_host_header_and_limits(box: Box) -> None:
    box.start()
    assert box.send("GET", "/", Host="evil.example").status == 421
    assert box.send("GET", "/", Host=f"localhost:{box.port}").status == 200
    assert box.send("POST", "/api/runs", b"{}", Content_Length=str(2**21)).status == 413
    assert box.send("POST", "/api/runs", b"[1]").status == 400
    assert box.send("GET", "/api/runs?limit=x").status == 400
    assert box.send("GET", "/api/runs/none").status == 404
    assert "Open / for the page" in box.send("GET", "/runz").data["error"]
    assert box.send("POST", "/api/runs/--all/kill", {}).status == 404  # a path part never becomes an option


def test_page_headers_and_files(box: Box) -> None:
    box.start()
    for path, kind in {"/": "text/html", "/login": "text/html", "/app.js": "text/javascript", "/style.css": "text/css"}.items():
        reply = box.send("GET", path, auth="")
        assert reply.status == 200 and reply.headers["Content-Type"].startswith(kind)
        assert reply.headers["Content-Security-Policy"].startswith("default-src 'self'")
        assert reply.headers["X-Content-Type-Options"] == "nosniff" and "Access-Control-Allow-Origin" not in reply.headers
    for path in ("/../server.py", "/%2e%2e/server.py", "//etc/passwd", "/server.py", "/.."):
        assert box.send("GET", path, auth="").status == 404


def test_operator_files_and_panels(box: Box) -> None:
    look, panel = box.config / "look", box.config / "panel"
    look.mkdir()
    panel.mkdir()
    (look / "theme.css").write_text(":root { --accent: red; }")
    (panel / "panel.js").write_text("export default root => root.append('hi')")
    (box.config / "daemon.toml").write_text('ui_dir = "look"\n[ui.panels.demo]\ntitle = "Demo"\ndir = "panel"\nactions = ["pause"]\n')
    box.start()
    assert box.send("GET", "/theme.css", auth="").data == b":root { --accent: red; }"
    assert b"--accent" in box.send("GET", "/tokens.css", auth="").data
    assert box.send("GET", "/api/ui").data == {"panels": [{"name": "demo", "title": "Demo", "actions": ["pause"]}], "sign_out": False, "sessions": True}
    assert box.send("GET", "/api/ui", auth="").status == box.send("GET", "/ui/plugins/demo/panel.js", auth="").status == 401
    reply = box.send("GET", "/ui/plugins/demo/panel.js")
    assert reply.status == 200 and reply.headers["Content-Security-Policy"].startswith("default-src 'self'")
    (look / "late.css").symlink_to(box.config / "daemon.toml")
    for path in ("/ui/plugins/demo/../../daemon.toml", "/ui/plugins/demo/%2e%2e/look/theme.css", "/ui/plugins/other/panel.js", "/late.css"):
        assert box.send("GET", path).status == 404


def test_run_details_events_and_replay(box: Box) -> None:
    box.write("echo", ECHO)
    box.start()
    run_id = box.send("POST", "/api/runs", {"path": "echo/workflow.py", "vars": {}}).data["run_id"]
    run = wait(lambda: (run := box.send("GET", f"/api/runs/{run_id}").data)["state"] == "SUCCEEDED" and run)
    assert len(run["code_digest"]) == 64 and run["steps"][0]["cached"] is False and run["steps"][0]["duration_s"] >= 0
    rows = box.send("GET", f"/api/runs/{run_id}/events").data
    assert [row["seq"] for row in rows] == sorted(row["seq"] for row in rows) and rows[-1]["type"] == "run.SUCCEEDED"
    assert box.send("POST", f"/api/runs/{run_id}/replay", {}).data == {"run_id": run_id, "result": "HIT", "component": None}
    assert box.send("GET", "/api/runs/absent/events").status == 404


def events(box: Box, address: str, count: int, **headers: str) -> list[dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", box.port, timeout=10)
    connection.request("GET", address, headers={"Authorization": f"Bearer {box.token}"} | headers)
    reply = connection.getresponse()
    assert reply.headers["Content-Type"] == "text/event-stream"
    found: list[dict[str, Any]] = []
    while len(found) < count:
        line = reply.readline().decode()
        if line.startswith("data: "):
            found.append(json.loads(line[6:]))
    connection.close()
    return found


def test_events_are_complete_and_continue(box: Box) -> None:
    box.write("echo", ECHO)
    box.start()
    box.until(box.run("echo/workflow.py"), "SUCCEEDED")
    first = events(box, "/api/events?after=0", 4)
    assert [event["type"] for event in first] == ["run.RUNNING", "attempt.RUNNING", "attempt.SUCCEEDED", "run.SUCCEEDED"]
    assert set(first[0]) == {"seq", "run_id", "type", "payload", "at"}
    again = events(box, "/api/events?after=0", 2, **{"Last-Event-ID": str(first[1]["seq"])})
    assert again == first[2:]


def test_webhook(box: Box) -> None:
    box.write("echo", ECHO)
    (box.config / "daemon.toml").write_text(
        '[webhooks.echo]\npath = "echo/workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n'
        '[webhooks.lost]\npath = "echo/workflow.py"\nsecret_ref = "env://ABSENT"\n')
    box.start()
    assert box.process and box.process.stderr and "warning: webhook lost: env://ABSENT is not available" in box.process.stderr.readline()
    now = int(time.time())
    assert box.hook(b'{"a": 1}', secret="wrong").status == 401
    assert box.hook(b'{"a": 1}', name="absent").status == 401
    assert box.hook(b'{"a": 1}', name="lost").status == 503
    assert box.hook(b'{"a": 1}', stamp=now - 301).status == 401
    assert box.hook(b'{"a": 1}', stamp=now - 60).status == 401  # before the start: possibly a replay
    assert box.hook(b'{"a": 1}', stamp=now + 400).status == 401
    reply = box.hook(b'{"a": 1}', stamp=now + 2)
    assert reply.status == 202 and set(reply.data) == {"run_id", "state"}
    assert box.until(reply.data["run_id"], "SUCCEEDED")["output"] == {"event": {"a": 1}}
    assert box.hook(b'{"a": 1}', stamp=now + 2).status == 409
    assert box.hook(b"[]").status == 400
    assert SECRET not in box.stop()


def test_stop_leaves_no_process_and_a_resumable_run(box: Box) -> None:
    box.write("slow", SLOW)
    box.start()
    run_id = box.run("slow/workflow.py")
    wait((box.root / "started").exists)
    assert box.process
    group = subprocess.run(["pgrep", "-P", str(box.process.pid)], capture_output=True, text=True).stdout.split()
    assert group
    box.stop()
    for pid in group:
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)
    box.start()
    assert box.send("GET", f"/api/runs/{run_id}").data["state"] == "RUNNING"
    (box.root / "started").unlink()
    assert box.send("POST", f"/api/runs/{run_id}/resume", {}).data == {"run_id": run_id, "state": "RUNNING"}
    wait((box.root / "started").exists)
    assert box.send("POST", f"/api/runs/{run_id}/kill", {}).status == 202
    assert box.until(run_id, "FAILED")


def test_pause_kill_all_and_rearm(box: Box) -> None:
    box.write("slow", SLOW)
    box.write("echo", ECHO)
    box.start()
    first = box.run("slow/workflow.py")
    wait((box.root / "started").exists)
    assert box.send("POST", f"/api/runs/{first}/pause", {}).status == 202
    box.until(first, "PAUSED")
    (box.root / "started").unlink()
    second = box.run("slow/workflow.py")
    wait((box.root / "started").exists)
    assert box.send("POST", "/api/kill-all", {}).status == 200
    box.until(second, "FAILED")
    blocked = box.send("POST", "/api/runs", {"path": "echo/workflow.py"}).data
    assert blocked["run_id"] is None and blocked["state"] == "REFUSED"
    assert box.send("POST", "/api/rearm", {}).status == 200
    box.until(box.run("echo/workflow.py"), "SUCCEEDED")


def test_halt_is_visible_also_without_a_journal_event(box: Box) -> None:
    box.write("echo", ECHO)
    box.start()
    assert box.send("GET", "/api/status").data == {"halted": False}
    box.until(box.run("echo/workflow.py"), "SUCCEEDED")
    connection = http.client.HTTPConnection("127.0.0.1", box.port, timeout=20)
    connection.request("GET", "/api/events", headers={"Authorization": f"Bearer {box.token}"})
    reply = connection.getresponse()
    assert reply.readline() == b": connected\n"
    box.send("POST", "/api/kill-all", {})
    assert [reply.readline() for _ in range(3)][1:] == [b"event: status\n", b'data: {"halted": true}\n']
    connection.close()
    assert box.send("GET", "/api/status").data == {"halted": True}
    box.send("POST", "/api/rearm", {})
    assert box.send("GET", "/api/status").data == {"halted": False}


def test_old_approval_stays_visible_and_kill_closes_a_waiting_run(box: Box) -> None:
    box.write("ask", ASK)
    box.write("echo", ECHO)
    box.start()
    old = box.run("ask/workflow.py")
    box.until(old, "WAITING_APPROVAL")
    box.until(box.run("echo/workflow.py"), "SUCCEEDED")
    assert [run["run_id"] for run in box.send("GET", "/api/runs?limit=1").data][1:] == [old]
    [item] = box.send("GET", "/api/approvals").data
    assert (item["run_id"], item["workflow"], item["step"], item["request"]["target"]) == (old, "ask", "work", "note")
    assert box.send("POST", f"/api/runs/{old}/kill", {}).status == 202
    box.until(old, "FAILED")
    assert box.send("GET", "/api/approvals").data == [] and not (box.root / "notes").exists()


def test_control_commands_have_the_agreed_form(tmp_path: Path) -> None:
    from unop_daemon.workspace import Rejected, Workspace
    stub = tmp_path / "stub.py"
    stub.write_text("import sys\nif 'fail' in sys.argv: sys.exit('unop: no')\nprint(sys.argv[1:])")
    workspace = Workspace(tmp_path, [sys.executable, str(stub)])
    try:
        assert workspace.act("kill", "--all") == {"message": "['kill', '--all']"}
        with pytest.raises(Rejected, match="no"):
            workspace.act("fail")
    finally:
        workspace.close()


@pytest.mark.parametrize("text", ['hots = "x"', '[webhooks.a]\npath = "../x.py"\nsecret_ref = "env://A"', "["])
def test_wrong_operator_file_stops_the_start(box: Box, text: str) -> None:
    (box.config / "daemon.toml").write_text(text)
    process = box.popen()
    error = process.communicate(timeout=20)[1]
    assert process.returncode == 1 and error.startswith("unop-daemon: ") and "Traceback" not in error


def test_token_that_other_users_can_read_is_refused(box: Box) -> None:
    (box.config / "daemon.token").write_text("x" * 40)
    (box.config / "daemon.token").chmod(0o644)
    process = box.popen()
    assert "chmod 600" in process.communicate(timeout=20)[1] and process.returncode == 1


# Negative tests.

def test_each_control_address_needs_the_token(box: Box) -> None:
    box.write("ask", ASK)
    box.start()
    run_id = box.run("ask/workflow.py")
    [item] = box.until(run_id, "WAITING_APPROVAL")["approvals"]
    paths = ["/api/runs", "/api/kill-all", "/api/rearm", f"/api/approvals/{item['approval_id']}",
             *(f"/api/runs/{run_id}/{action}" for action in ("resume", "rollback", "kill", "pause", "fork", "steer"))]
    for path in paths:
        for auth in ("", "Bearer ", "Bearer wrong", f"Bearer {box.token[:-1]}", f"Token {box.token}"):
            assert box.send("POST", path, {"grant": True, "path": "ask/workflow.py", "from": "work", "message": "x"}, auth=auth).status == 401, path
    assert len(box.send("GET", "/api/runs").data) == 1
    assert box.send("GET", f"/api/runs/{run_id}").data["state"] == "WAITING_APPROVAL" and not (box.root / "notes").exists()
    assert not (box.root / ".runtime/HALT").exists()


def test_default_address_is_loopback_only(box: Box) -> None:
    box.start()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))  # sends nothing: it selects the network address of this computer
            address = sock.getsockname()[0]
    except OSError:  # no route to other networks
        address = socket.gethostbyname(socket.gethostname())
    if address.startswith("127."):
        pytest.skip("this computer has no network address")
    with pytest.raises(OSError):
        socket.create_connection((address, box.port), timeout=2).close()


def test_webhook_replay_is_refused_after_a_restart(box: Box) -> None:
    box.write("echo", ECHO)
    (box.config / "daemon.toml").write_text('[webhooks.echo]\npath = "echo/workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n'
                                            '[webhooks.twin]\npath = "echo/workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n')
    box.start()
    stamp = int(time.time()) + 60  # the clock of the sender is ahead
    reply = box.hook(b"{}", stamp=stamp)
    assert reply.status == 202
    box.until(reply.data["run_id"], "SUCCEEDED")
    assert box.hook(b"{}", stamp=stamp, name="twin").status == 409
    box.stop()
    box.start()
    assert box.hook(b"{}", stamp=stamp).status == 409
    assert box.hook(b'{"new": 1}', stamp=stamp).status == 202
    assert SECRET not in (box.root / ".runtime/webhooks.json").read_text()


def test_webhook_signature_covers_the_body_and_the_time(box: Box) -> None:
    box.write("echo", ECHO)
    (box.config / "daemon.toml").write_text('[webhooks.echo]\npath = "echo/workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n')
    box.start()
    now = str(int(time.time()) + 1)
    mac = "sha256=" + hmac.new(SECRET.encode(), now.encode() + b".{}", hashlib.sha256).hexdigest()

    def post(body: bytes, stamp: str, signature: str) -> int:
        return box.send("POST", "/hooks/echo", body, auth="", X_Unop_Timestamp=stamp, X_Unop_Signature=signature).status

    assert post(b'{"x": 1}', now, mac) == post(b"{}", str(int(now) + 1), mac) == post(b"{}", now, "") == 401
    assert post(b"{}", now, mac.removeprefix("sha256=")) == post(b"{}", "", mac) == post(b"{}", "-1", mac) == 401
    assert box.send("GET", "/api/runs").data == []
    assert post(b"{}", now, mac) == 202


def test_a_delivery_that_starts_no_run_can_come_again(box: Box) -> None:
    declare(box, "flow", f'enabled = true\nsecret_ref = "env://HOOK_SECRET"\nname = "echo"')
    box.start()
    now = int(time.time())
    assert box.send("POST", "/api/kill-all", {}).status == 200
    reply = box.hook(b"{}", stamp=now)
    assert reply.status == 503 and reply.data == {"run_id": None, "state": "REFUSED"}
    assert box.send("POST", "/api/rearm", {}).status == 200
    assert box.hook(b"{}", stamp=now).status == 202  # the same signature


def test_the_list_has_a_workflow_with_only_a_config_file(box: Box) -> None:
    for name, head in (("plain", '# dependencies = ["unop", "unop-ldap"]'), ("pinned", '# dependencies = [\n#   "unop>=0.1",\n# ]'), ("tool", '# dependencies = ["requests", "unop-ldap"]')):
        (box.root / name).mkdir()
        (box.root / name / "workflow.py").write_text(f"# /// script\n{head}\n# ///\nfrom unop import Workflow\nwf = Workflow()\n")
        (box.root / name / "config.toml").write_text(f'[workflow]\nname = "{name}"\n')
    (box.root / "open.py").write_text('# /// script\n# [tool.unop]\n# name = "open"\nx = 1\n')  # the end of the block is absent
    box.start()
    rows = box.send("GET", "/api/workflows").data
    assert [row["name"] for row in rows] == ["open", "pinned", "plain"] and "expected one" in rows[0]["error"]


def test_steer(box: Box) -> None:
    box.write("ask", ASK)
    box.start()
    run_id = box.run("ask/workflow.py")
    [item] = box.until(run_id, "WAITING_APPROVAL")["approvals"]
    path = f"/api/runs/{run_id}/steer"
    cookie = box.send("POST", "/login", {"token": box.token}, auth="", Origin=f"http://127.0.0.1:{box.port}").headers["Set-Cookie"]
    for origin in ({}, {"Origin": "http://evil.example"}):
        assert box.send("POST", path, {"message": "x"}, auth="", Cookie=cookie.split(";")[0], **origin).status == 403
    for wrong in ({}, {"message": 1}, {"message": " "}, {"message": "x" * 4001}):
        assert box.send("POST", path, wrong).status in (400, 409), wrong
    assert box.send("POST", "/api/runs/absent/steer", {"message": "x"}).status == 404
    assert box.send("POST", path, {"message": "\ud800"}).status == 400  # half of a surrogate pair: no program can get it
    text = "--deny; $(touch pwned) `id`\nsecond line"
    assert box.send("POST", path, {"message": text}).status == 202
    run = box.send("GET", f"/api/runs/{run_id}").data
    assert [(row["message"], row["state"]) for row in run["steers"]] == [(text, "WAITING")]
    assert run["state"] == "WAITING_APPROVAL" and not (box.root / "pwned").exists()  # a directive approves nothing
    box.send("POST", f"/api/approvals/{item['approval_id']}", {"grant": True})
    assert box.until(run_id, "SUCCEEDED")["steers"][0]["state"] == "GIVEN"
    assert box.send("POST", path, {"message": "late"}).status == 409


def test_kill_all_blocks_a_workspace_without_a_journal(box: Box) -> None:
    box.write("echo", ECHO)
    box.start()
    assert box.send("POST", "/api/kill-all", {}).status == 200 and box.send("GET", "/api/status").data == {"halted": True}
    assert box.send("POST", "/api/runs", {"path": "echo/workflow.py"}).data["run_id"] is None


def test_workspaces_are_isolated(box: Box) -> None:
    a, b = box.root / "a", box.root / "b"
    for root in (a, b):
        box.write("slow", SLOW, root)
        box.write("ask", ASK, root)
        box.write("echo", ECHO, root)
    box.write("only-b", ECHO, b)
    box.env["B_SECRET"] = "secret-of-b"
    (box.config / "daemon.toml").write_text(  # a from the file, b from the command
        f'[webhooks.echo]\npath = "echo/workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n[workspaces.a]\npath = "{a}"\n'
        '[workspaces.b]\npath = "/none"\n[workspaces.b.webhooks.echo]\npath = "echo/workflow.py"\nsecret_ref = "env://B_SECRET"\n')
    box.arguments = ("--workspace", f"b={b}")
    box.start()
    assert box.send("GET", "/api/workspaces").data == [{"name": "a", "default": True, "halted": False}, {"name": "b", "default": False, "halted": False}]
    of_b = "/api/workspaces/b"
    names = lambda prefix: {item["name"] for item in box.send("GET", f"{prefix}/workflows").data}
    assert names("/api") == names("/api/workspaces/a") == {"slow", "ask", "echo"} and names(of_b) == {"slow", "ask", "echo", "only-b"}

    in_a = box.run("slow/workflow.py")
    in_b = box.send("POST", f"{of_b}/runs", {"path": "slow/workflow.py"}).data["run_id"]
    asked = box.send("POST", f"{of_b}/runs", {"path": "ask/workflow.py"}).data["run_id"]
    wait(lambda: (a / "started").exists() and (b / "started").exists())
    assert [row["run_id"] for row in box.send("GET", "/api/runs").data] == [in_a]
    assert {row["run_id"] for row in box.send("GET", f"{of_b}/runs").data} == {in_b, asked}
    # A run or an approval has an address in its own workspace only.
    [approval] = wait(lambda: box.send("GET", f"{of_b}/approvals").data)
    assert box.send("GET", "/api/approvals").data == []
    for method, path in (("GET", f"/api/runs/{in_b}"), ("GET", f"/api/runs/{in_b}/events"), ("POST", f"/api/runs/{in_b}/kill"), ("GET", f"{of_b}/runs/{in_a}")):
        assert box.send(method, path, {} if method == "POST" else None).status == 404
    assert box.send("POST", f"/api/approvals/{approval['approval_id']}", {"grant": True}).status == 404 and not (a / "notes").exists()

    # The stop of a leaves b open.
    assert box.send("POST", "/api/kill-all", {}).status == 200
    box.until(in_a, "FAILED")
    assert box.send("GET", f"{of_b}/runs/{in_b}").data["state"] == "RUNNING"
    assert (a / ".runtime/HALT").exists() and not (b / ".runtime/HALT").exists()
    assert box.send("GET", "/api/status").data == {"halted": True} and box.send("GET", f"{of_b}/status").data == {"halted": False}
    assert box.send("POST", f"{of_b}/approvals/{approval['approval_id']}", {"grant": True}).status == 202
    wait(lambda: (b / "notes").exists())
    assert box.send("POST", f"{of_b}/rearm", {}).status == 200 and (a / ".runtime/HALT").exists()

    # Each workspace has its own memory of deliveries, and the secret of one does not open the other.
    assert box.send("POST", "/api/rearm", {}).status == 200
    assert box.hook(b"{}").status == 202 and box.hook(b"{}", name="b/echo").status == 401
    assert box.hook(b"{}", name="b/echo", secret="secret-of-b").status == 202 and box.hook(b"{}", name="none/echo").status == 404
    seen = [json.loads((root / ".runtime/webhooks.json").read_text()) for root in (a, b)]
    assert len(seen[0]) == len(seen[1]) == 1 and seen[0].keys() != seen[1].keys()

    # One address stops them all.
    reply = box.send("POST", "/api/workspaces/kill-all", {})
    assert reply.status == 200 and [(item["workspace"], item["stopped"]) for item in reply.data["workspaces"]] == [("a", True), ("b", True)]
    assert (a / ".runtime/HALT").exists() and (b / ".runtime/HALT").exists()
    for path in ("/api/workspaces", f"{of_b}/runs", f"{of_b}/events"):
        assert box.send("GET", path, auth="").status == 401
    assert box.send("GET", "/api/workspaces/none/runs").status == 404 and box.send("GET", "/api/workspaces/../runs").status == 404


def test_events_of_a_named_workspace(box: Box) -> None:
    other = box.root.parent / "other"
    box.write("echo", ECHO)
    box.write("echo", ECHO, other)
    box.arguments = ("--root", str(box.root), "--workspace", f"other={other}")
    box.start()
    assert [item["name"] for item in box.send("GET", "/api/workspaces").data] == ["default", "other"]
    here = box.run("echo/workflow.py")
    there = box.send("POST", "/api/workspaces/other/runs", {"path": "echo/workflow.py"}).data["run_id"]
    connection = http.client.HTTPConnection("127.0.0.1", box.port, timeout=20)
    connection.request("GET", "/api/workspaces/other/events?after=0", headers={"Authorization": f"Bearer {box.token}"})
    reply, text = connection.getresponse(), ""
    while "run.SUCCEEDED" not in text:
        text += reply.readline().decode()
    connection.close()
    assert there in text and here not in text


@pytest.mark.parametrize("arguments, table, message", [
    (("--workspace", "a"), "", "NAME=PATH"), (("--workspace", "A=."), "", "lowercase"), (("--workspace", "a=/none"), "", "not a directory"),
    (("--workspace", "a=.", "--workspace", "b=."), "", "same directory"), (("--root", ".", "--workspace", "default=.."), "", "different name"),
    ((), '[workspaces.a]\npath = "x"\nother = 1\n', "other"),
    (("--workspace", "a=.", "--workspace", "b=.."), "".join(f'[workspaces.{name}]\npath = "."\n[workspaces.{name}.webhooks.x]\n'
     'path = "echo/workflow.py"\nsecret_ref = "env://S"\n' for name in "ab"), "must not use the same secret_ref")])
def test_wrong_workspaces_stop_the_start(box: Box, arguments: tuple[str, ...], table: str, message: str) -> None:
    box.write("echo", ECHO, box.home)
    (box.config / "daemon.toml").write_text(table)
    box.arguments = arguments or ("--workspace", "z=.")
    process = box.popen()
    error = process.communicate(timeout=20)[1]
    assert process.returncode == 1 and message in error


def test_an_accepted_workflow_file_has_its_own_webhook(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    box.env["SECOND_SECRET"] = "a-second-secret-value"
    second = box.root.parent / "second"
    path = declare(box, "auto", ON)
    declare(box, "renamed", 'enabled = true\nname = "Disk_1"\nsecret_ref = "env://HOOK_SECRET"')
    declare(box, "auto", 'enabled = true\nsecret_ref = "env://SECOND_SECRET"', second)
    box.arguments = ("--root", str(box.root), "--workspace", f"second={second}")
    box.start()
    now = int(time.time()) + 2
    reply = box.hook(b'{"a": 1}', name="auto", stamp=now)
    assert reply.status == 202 and box.until(reply.data["run_id"], "SUCCEEDED")["output"] == {"event": {"a": 1}}
    assert box.hook(b'{"a": 1}', name="auto", stamp=now).status == 409  # one time only
    assert box.hook(b'{"a": 1}', name="Disk_1", stamp=now).status == 409  # also at another address
    assert box.hook(b'{"a": 2}', name="Disk_1", stamp=now).status == 202 and box.hook(b"{}", name="renamed", stamp=now).status == 401
    assert box.hook(b"{}", name="auto", secret="wrong", stamp=now).status == 401 and box.hook(b"{}", name="auto", stamp=now + 900).status == 401
    assert box.hook(b"{}", name="second/auto", stamp=now).status == 401
    reply = box.hook(b"{}", name="second/auto", secret="a-second-secret-value", stamp=now)
    assert reply.status == 202 and box.send("GET", f"/api/workspaces/second/runs/{reply.data['run_id']}").status == 200
    path.write_text(path.read_text() + "# changed\n")
    reply = box.hook(b'{"a": 3}', name="auto", stamp=now)
    assert (reply.status, reply.data) == (409, {"run_id": None, "state": "NOT_ACCEPTED"})
    accepted(box, path)
    assert box.hook(b'{"a": 3}', name="auto", stamp=now).status == 202
    assert SECRET not in box.stop()


def test_a_webhook_in_a_file_is_off_without_the_operator(box: Box) -> None:
    declare(box, "new", ON, accept=False)
    declare(box, "off", 'enabled = false\nsecret_ref = "env://HOOK_SECRET"')
    declare(box, "default", 'secret_ref = "env://HOOK_SECRET"')
    box.write("none", ECHO)
    declare(box, "absent", 'enabled = true\nsecret_ref = "env://ABSENT"')
    box.start()
    now = int(time.time()) + 2
    assert box.hook(b"{}", name="new", stamp=now).data["state"] == "NOT_ACCEPTED"
    assert [box.hook(b"{}", name=name, stamp=now).status for name in ("off", "default", "none", "unknown", "absent")] == [401, 401, 401, 401, 503]
    # the policy covers the tools of the file, but it does not permit a start from the network
    reply = box.send("POST", "/api/runs", {"path": "new/workflow.py"})
    assert reply.data["state"] == "NOT_ACCEPTED" and box.send("GET", "/api/runs").data == []


def test_daemon_toml_wins_and_conflicts_are_refused(box: Box) -> None:
    other = box.root.parent / "other"
    box.write("echo", ECHO)
    declare(box, "twin", 'enabled = true\nname = "echo"\nsecret_ref = "env://ABSENT"')
    declare(box, "a", 'enabled = true\nname = "same"\nsecret_ref = "env://HOOK_SECRET"')
    declare(box, "b", 'enabled = true\nname = "same"\nsecret_ref = "env://HOOK_SECRET"')
    declare(box, "shadow", 'enabled = true\nname = "one"\nsecret_ref = "env://HOOK_SECRET"')
    declare(box, "thief", 'enabled = true\nname = "one"\nsecret_ref = "env://HOOK_SECRET"', accept=False)
    declare(box, "far", ON, other)
    (box.config / "daemon.toml").write_text('[webhooks.echo]\npath = "echo/workflow.py"\nsecret_ref = "env://HOOK_SECRET"\n')
    box.arguments = ("--root", str(box.root), "--workspace", f"other={other}")
    box.start()
    now = int(time.time()) + 2
    reply = box.hook(b'{"n": 1}', name="echo", stamp=now)
    assert reply.status == 202 and box.until(reply.data["run_id"], "SUCCEEDED")["workflow"] == "echo"
    reply = box.hook(b'{"n": 2}', name="same", stamp=now)
    assert reply.status == 409 and "two accepted workflows" in reply.data["error"]
    for name in ("other/far", "one"):
        reply = box.hook(b'{"n": 3}', name=name, stamp=now)
        assert reply.status == 409 and "same secret_ref" in reply.data["error"]
    (other / "far/workflow.py").unlink()
    assert box.hook(b'{"n": 4}', name="one", stamp=now).status == 202  # a file that nobody accepted blocks nothing


def test_docs_schemas_skills_and_plugins_are_the_same_as_in_the_terminal(box: Box) -> None:
    box.start()

    def cli(*args: str) -> str:
        return subprocess.run([sys.executable, "-m", "unop.cli", *args], env=box.env, capture_output=True, text=True, check=True, timeout=60).stdout

    topics = box.send("GET", "/api/docs").data
    assert "workflow" in topics
    for topic in topics:
        assert box.send("GET", f"/api/docs/{topic}").data == {"name": topic, "text": cli("docs", topic)}
    assert box.send("GET", "/api/schema").data == ["config", "connections", "policy"]
    for name in ("config", "connections", "policy"):
        assert box.send("GET", f"/api/schema/{name}").data == json.loads(cli("schema", name))
    skills = box.send("GET", "/api/skills").data
    assert skills == cli("skills").split()
    assert box.send("GET", f"/api/skills/{skills[0]}").data == {"name": skills[0], "text": cli("skills", skills[0])}
    folder = box.config / "plugins/mine"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["runner:mine"]\nentrypoint = "plugin:Mine"\n')
    plugins = {row["name"]: row["provides"] for row in box.send("GET", "/api/plugins").data}
    assert plugins["mine"] == ["runner:mine"] and all(name in cli("plugin", "list") for name in plugins)
    for path in ("docs/absent", "schema/absent", "skills/..", "skills/absent", "docs/workflow/x", "plugins/x"):
        assert box.send("GET", f"/api/{path}").status == 404
    for path in ("docs", "docs/workflow", "schema", "schema/config", "skills", f"skills/{skills[0]}", "plugins"):
        assert box.send("GET", f"/api/{path}", auth="").status == 401


def test_dry_run_over_http(box: Box) -> None:
    other = box.root.parent / "other"
    box.write("ask", ASK)
    box.write("echo", ECHO, other)
    box.arguments = ("--root", str(box.root), "--workspace", f"other={other}")
    box.start()
    body: dict[str, Any] = {"path": "ask/workflow.py", "dry_run": True, "fixtures": {"agent work": {"output": "from the fixture"}}}
    reply = box.send("POST", "/api/runs", body)
    assert reply.status == 200 and reply.data["dry_run"] is True and reply.data["state"] == "SUCCEEDED" and reply.data["trace"]
    reply = box.send("POST", "/api/workspaces/other/runs", {"path": "echo/workflow.py", "vars": {"a": 1}, "dry_run": True})
    assert reply.status == 200 and reply.data["output"] == {"a": 1}
    assert not (box.root / "notes").exists() and not (box.root / ".runtime/journal.db").exists() and not (other / ".runtime").exists()
    for wrong in ({"dry_run": "true"}, {"dry_run": 1}, {"dry_run": None}, {"fixtures": []}, {"dry_run": False}):
        assert box.send("POST", "/api/runs", body | wrong).status == 400  # and not a live run
    assert box.send("GET", "/api/runs").data == []
    reply = box.send("POST", "/api/runs", body | {"fixtures": {"agent work": {"wrong": 1}}})
    assert reply.data["state"] == "REFUSED" and "fixture" in reply.data["error"]
    box.policy.write_text("")
    assert box.send("POST", "/api/runs", body).data["state"] == "NOT_ACCEPTED"
