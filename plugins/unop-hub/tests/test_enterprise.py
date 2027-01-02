"""Users with roles, the actor in the journal, TLS and mTLS, and the queue after a restart. Real servers on this computer."""

import http.client
import json
import os
import signal
import sqlite3
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_hub.channel import OutboundNode, Queue
from unop_hub.nodes import HubError, NodeError, NodeTable

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "ask"
# tools = ["note"]
# ///
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall

class Model:
    def spec(self, model):
        return RunnerSpec("model", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        await invoke(ToolCall("1", "note", {"text": "hi"}))
        return AgentDone("done", "m", {})

wf = Workflow(runner=Model())

@wf.tool(irreversible=True)
async def note(ctx, text: str) -> str:
    return text

@wf.step("work")
async def work(ctx) -> str:
    return await ctx.agent.run("go", tools=["note"])
'''
ROLES = ("viewer", "operator", "approver")
USERS = "".join(f'[users.{role}-1]\ntoken_ref = "env://{role.upper()}"\nrole = "{role}"\n' for role in ROLES)


def token(name: str) -> str:
    return f"token-of-{name}-0123456789-0123456789-0123456789"


def wait[T](condition: Callable[[], T], seconds: float = 30) -> T:
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "timeout"
        time.sleep(0.05)
    return value


class Program:
    def __init__(self, tmp: Path, name: str, module: str, *arguments: str) -> None:
        self.config, self.root = tmp / name / "home/.config/unop", tmp / name / "work"
        self.config.mkdir(parents=True)
        self.root.mkdir()
        (self.config / "policy.toml").write_text('tools = ["note"]\n')
        (self.root / "ask.py").write_text(FLOW)
        self.module, self.arguments, self.port, self.tls = module, arguments, 0, None
        self.env = {"HOME": str(tmp / name / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
                    **{role.upper(): token(role) for role in ROLES}, "NODE": token("node")}
        self.process: subprocess.Popen[str] | None = None
        self.tls: ssl.SSLContext | None

    def popen(self) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-m", self.module, *self.arguments], env=self.env, cwd=self.root, text=True, stderr=subprocess.PIPE)

    def start(self) -> None:
        self.process = self.popen()
        if self.module == "unop_hub.agent":
            return
        assert self.process.stderr
        line = self.process.stderr.readline()
        assert "://127.0.0.1:" in line, line + self.process.stderr.read()
        self.port = int(line.rsplit(":", 1)[1].split("/")[0])
        self.process.stderr.readline()

    def stop(self) -> None:
        if self.process:
            self.process.send_signal(signal.SIGTERM)
            self.process.communicate(timeout=20)
            self.process = None

    def send(self, method: str, path: str, body: Any = None, user: str = "", **headers: str) -> tuple[int, Any]:
        """Without a user: the token of the server."""
        name = "daemon.token" if self.module == "unop_daemon.server" else "hub.token"
        value = token(user) if user else (self.config / name).read_text().strip()
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=50, context=self.tls) if self.tls \
            else http.client.HTTPConnection("127.0.0.1", self.port, timeout=50)
        try:
            connection.request(method, path, None if body is None else json.dumps(body).encode(), {"Authorization": f"Bearer {value}"} | headers)
            reply = connection.getresponse()
            data = reply.read()
            return reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else reply.headers
        finally:
            connection.close()

    def actors(self) -> dict[str, str]:
        """The event types of the journal, and the last actor of each."""
        with sqlite3.connect(self.root / ".runtime/journal.db") as journal:
            return dict(journal.execute("SELECT type, payload ->> 'actor' FROM events WHERE payload ->> 'actor' IS NOT NULL ORDER BY seq"))


@pytest.fixture
def program(tmp_path: Path) -> Iterator[Callable[..., Program]]:
    made: list[Program] = []

    def make(*arguments: str) -> Program:
        made.append(Program(tmp_path, *arguments))
        return made[-1]

    yield make
    for item in reversed(made):
        item.stop()


POSTS = {"run": ["runs", "runs/x/resume", "runs/x/pause", "runs/x/steer", "runs/x/replay", "runs/x/fork"], "approve": ["approvals/x"],
         "admin": ["runs/x/rollback", "runs/x/kill", "kill-all", "rearm"]}
RIGHTS = {"viewer": (), "operator": ("run",), "approver": ("approve",)}


def matrix(box: Program, base: str) -> None:
    for role, rights in RIGHTS.items():
        assert box.send("GET", "/api/runs", user=role)[0] == 200
        for right, paths in POSTS.items():
            for path in paths:
                status, reply = box.send("POST", base + path, {}, role)
                assert (status == 403) is (right not in rights), (role, path, status, reply)
                assert status != 403 or f"{role}-1 cannot do this" in reply["error"]
    assert box.send("GET", "/api/runs", user="stranger")[0] == 401


def test_roles_and_actors_of_the_daemon(program: Any) -> None:
    box = program("one", "unop_daemon.server", "--port", "0")
    (box.config / "daemon.toml").write_text(USERS)
    box.start()
    matrix(box, "/api/")
    matrix(box, "/api/workspaces/default/")
    assert box.send("GET", "/api/status")[1] == {"halted": False}  # the refused kill-all did nothing
    run = box.send("POST", "/api/runs", {"path": "ask.py"}, "operator")[1]["run_id"]
    [item] = wait(lambda: box.send("GET", "/api/approvals", user="viewer")[1])
    assert box.send("POST", f"/api/runs/{run}/steer", {"message": "Be short."}, "operator")[0] == 202
    assert box.send("POST", f"/api/approvals/{item['approval_id']}", {"grant": True}, "operator")[0] == 403
    assert box.send("POST", f"/api/approvals/{item['approval_id']}", {"grant": True}, "approver")[0] == 202
    wait(lambda: box.send("GET", f"/api/runs/{run}")[1]["state"] == "SUCCEEDED")
    uid = f"(uid:{os.getuid()})"
    actors = box.actors()
    assert actors["run.steer"] == f"operator-1 {uid}" and actors["approval.GRANTED"] == f"approver-1 {uid}"
    with sqlite3.connect(box.root / ".runtime/journal.db") as journal:
        assert journal.execute("SELECT actor FROM approvals").fetchall() == [(f"approver-1 {uid}",)]
        assert journal.execute("SELECT actor FROM steers").fetchall() == [(f"operator-1 {uid}",)]
        first = journal.execute("SELECT payload ->> 'actor' FROM events WHERE type = 'run.RUNNING' ORDER BY seq").fetchone()
        assert first == (f"operator-1 {uid}",)
    assert box.send("POST", f"/api/runs/{run}/rollback", {})[0] == 202
    wait(lambda: box.actors().get("run.ROLLING_BACK") == f"admin {uid}")


def test_a_user_signs_in_on_the_page_with_the_own_token(program: Any) -> None:
    box = program("one", "unop_daemon.server", "--port", "0")
    (box.config / "daemon.toml").write_text(USERS)
    box.start()
    origin = {"Origin": f"http://127.0.0.1:{box.port}"}
    connection = http.client.HTTPConnection("127.0.0.1", box.port, timeout=20)
    connection.request("POST", "/login", json.dumps({"token": token("viewer")}).encode(), origin)
    reply = connection.getresponse()
    cookie = {"Cookie": reply.headers["Set-Cookie"].split(";")[0]}
    connection.close()
    assert reply.status == 200 and token("viewer") not in cookie["Cookie"]

    def with_cookie(method: str, path: str) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", box.port, timeout=20)
        connection.request(method, path, b"{}" if method == "POST" else None, cookie | origin)
        status = connection.getresponse().status
        connection.close()
        return status

    assert with_cookie("GET", "/api/runs") == 200 and with_cookie("POST", "/api/kill-all") == 403 and with_cookie("POST", "/api/runs") == 403


@pytest.mark.parametrize("module, file", [("unop_daemon.server", "daemon.toml"), ("unop_hub", "hub.toml")])
def test_users_without_the_plugin_or_with_a_wrong_table_stop_the_start(program: Any, module: str, file: str) -> None:
    box = program("one", module, "--port", "0")
    (box.config / file).write_text('[users.bob]\ntoken_ref = "env://ABSENT"\nrole = "viewer"\n')
    process = box.popen()
    assert "user bob: env://ABSENT is not available" in process.communicate(timeout=20)[1] and process.returncode == 1
    code = f"import sys, unop.plugins as p\nfound = p.discover\np.discover = lambda: {{k: v for k, v in found().items() if k != 'access:users'}}\n" \
           f"from {module if module != 'unop_hub' else 'unop_hub.server'} import main\nsys.exit(main(['--port', '0']))"
    done = subprocess.run([sys.executable, "-c", code], env=box.env, cwd=box.root, capture_output=True, text=True, timeout=20)
    assert done.returncode == 1 and "The package unop-access is one" in done.stderr


def test_roles_and_actors_through_the_hub(program: Any, tmp_path: Path) -> None:
    """One node with a daemon, and one that calls the hub and has no port."""
    direct = program("direct", "unop_daemon.server", "--port", "0")
    direct.start()
    hub = program("hub", "unop_hub", "--port", "0")
    (hub.config / "hub.toml").write_text(f'{USERS}[nodes.direct]\nurl = "http://127.0.0.1:{direct.port}"\ntoken_ref = "file://{direct.config}/daemon.token"\n'
                                         '[nodes.away]\nmode = "outbound"\ntoken_ref = "env://NODE"\n')
    hub.start()
    away = program("away", "unop_hub.agent", "--hub", f"http://127.0.0.1:{hub.port}", "--token-ref", "env://NODE", "--root", str(tmp_path / "away/work"))
    away.start()
    wait(lambda: all(node["reachable"] for node in hub.send("GET", "/api/nodes")[1]))
    matrix(hub, "/api/nodes/direct/")
    assert [hub.send("POST", path, {}, "operator")[0] for path in ("/api/kill-all", "/api/sql", "/api/nodes/away/workspaces/kill-all")] == [403] * 3
    for node, box, by in (("direct", direct, "hub"), ("away", away, "hub")):
        body = {"path": "ask.py", "as": "somebody-else"}  # the hub replaces this name
        assert hub.send("POST", f"/api/nodes/{node}/runs", body, "operator")[0] == 202
        item = wait(lambda: next((row for row in hub.send("GET", "/api/approvals", user="viewer")[1] if row["node"] == node), None))
        assert hub.send("POST", f"/api/nodes/{node}/approvals/{item['approval_id']}", {"grant": True}, "approver")[0] == 202
        wait(lambda: box.actors().get("approval.GRANTED") == f"{by}/approver-1 (uid:{os.getuid()})")
        assert "somebody-else" not in str(box.actors())


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A CA, a certificate for 127.0.0.1, a client certificate, and a client certificate of a different CA."""
    folder = tmp_path_factory.mktemp("certs")

    def openssl(*words: str) -> None:
        subprocess.run(["openssl", *words], cwd=folder, check=True, capture_output=True)

    (folder / "ext").write_text("subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
    (folder / "ca.cnf").write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\n[dn]\n[v3]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n")
    for ca in ("ca", "other"):
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{ca}.key", "-out", f"{ca}.pem", "-subj", f"/CN={ca}", "-days", "2", "-config", "ca.cnf")
    for name, ca in (("server", "ca"), ("client", "ca"), ("stranger", "other")):
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={name}", "-config", "ca.cnf")
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key", "-set_serial", str(len(name)), "-days", "2", "-out", f"{name}.pem", "-extfile", "ext")
    for key in folder.glob("*.key"):
        key.chmod(0o600)
    return folder


def caller(certs: Path, name: str = "", ca: str = "ca") -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=certs / f"{ca}.pem")
    if name:
        context.load_cert_chain(certs / f"{name}.pem", certs / f"{name}.key")
    return context


def test_tls_and_mtls_of_the_daemon_and_the_hub(program: Any, certs: Path) -> None:
    files = ("--tls-cert", str(certs / "server.pem"), "--tls-key", str(certs / "server.key"))
    box = program("tls", "unop_daemon.server", "--port", "0", *files)
    box.start()
    box.tls = caller(certs)
    assert box.send("GET", "/api/runs") == (200, [])
    box.tls = caller(certs, ca="other")
    with pytest.raises(ssl.SSLCertVerificationError):
        box.send("GET", "/api/runs")
    box.tls = None
    with pytest.raises((OSError, http.client.HTTPException)):  # no plain HTTP on this port
        box.send("GET", "/api/runs")

    strict = program("mtls", "unop_daemon.server", "--port", "0", *files, "--tls-client-ca", str(certs / "ca.pem"))
    strict.start()
    for name in ("", "stranger"):
        strict.tls = caller(certs, name)
        with pytest.raises((OSError, http.client.HTTPException)):  # also with the correct token
            strict.send("GET", "/api/runs")
    strict.tls = caller(certs, "client")
    assert strict.send("GET", "/api/runs") == (200, []) and strict.send("GET", "/api/runs", user="stranger")[0] == 401

    hub = program("hub", "unop_hub", "--port", "0", *files, "--tls-client-ca", str(certs / "ca.pem"))
    node = f'tls_ca = "{certs}/ca.pem"\ntls_cert = "{certs}/client.pem"\ntls_key = "{certs}/client.key"\n'
    (hub.config / "hub.toml").write_text(f'[nodes.good]\nurl = "https://127.0.0.1:{strict.port}"\ntoken_ref = "file://{strict.config}/daemon.token"\n{node}'
                                         f'[nodes.bad]\nurl = "https://127.0.0.1:{strict.port}"\ntoken_ref = "file://{strict.config}/daemon.token"\n'
                                         '[nodes.away]\nmode = "outbound"\ntoken_ref = "env://NODE"\n')
    hub.start()
    hub.tls = caller(certs, "client")
    away = program("away", "unop_hub.agent", "--hub", f"https://127.0.0.1:{hub.port}", "--token-ref", "env://NODE", "--workspace", "w=.",
                   "--tls-ca", str(certs / "ca.pem"), "--tls-cert", str(certs / "client.pem"), "--tls-key", str(certs / "client.key"))
    away.start()
    state = wait(lambda: (rows := {node["name"]: node["reachable"] for node in hub.send("GET", "/api/nodes")[1]})["good"] and rows["away"] and rows)
    assert not state["bad"]
    assert hub.send("POST", "/api/nodes/away/runs", {"path": "ask.py", "dry_run": True})[1]["state"] == "SUCCEEDED"
    words = ["--tls-cert", certs / "client.pem", "--tls-key", certs / "client.key", "query", "--hub", f"https://127.0.0.1:{hub.port}", "--tls-ca", certs / "ca.pem"]
    done = subprocess.run([sys.executable, "-m", "unop_hub", *map(str, words)], env=hub.env, cwd=hub.root, capture_output=True, text=True, timeout=60)
    assert '"complete": false' in done.stdout, done.stderr  # the node 'bad' has no certificate


def test_a_slow_handshake_stops_nobody(program: Any, certs: Path) -> None:
    import socket
    box = program("tls", "unop_daemon.server", "--port", "0", "--tls-cert", str(certs / "server.pem"), "--tls-key", str(certs / "server.key"))
    box.start()
    box.tls = caller(certs)
    with socket.create_connection(("127.0.0.1", box.port)):
        begin = time.monotonic()
        assert box.send("GET", "/api/runs")[0] == 200 and time.monotonic() - begin < 5


def test_actions_survive_a_restart_of_the_hub(program: Any, tmp_path: Path) -> None:
    hub = program("hub", "unop_hub", "--port", "0")
    (hub.config / "hub.toml").write_text('[nodes.away]\nmode = "outbound"\ntoken_ref = "env://NODE"\ncommand_ttl_s = 120\n')
    hub.start()
    status, reply = hub.send("POST", "/api/nodes/away/runs", {"path": "ask.py", "vars": {"from": "before the restart"}})
    assert status == 502 and "waits in the queue" in reply["error"]
    assert hub.process
    hub.process.kill()  # no clean end
    hub.process.communicate()
    file = hub.config / "hub_queue.db"
    assert file.stat().st_mode & 0o777 == 0o600 and all(item.stat().st_mode & 0o077 == 0 for item in hub.config.glob("hub_queue.db*"))
    hub.start()
    assert hub.send("GET", "/api/nodes")[1][0]["queued"] == 1
    away = program("away", "unop_hub.agent", "--hub", f"http://127.0.0.1:{hub.port}", "--token-ref", "env://NODE", "--root", str(tmp_path / "away/work"))
    away.start()
    [run] = wait(lambda: hub.send("GET", "/api/runs")[1])
    assert run["workflow"] == "ask" and hub.send("GET", "/api/nodes")[1][0]["queued"] == 0
    hub.stop()
    hub.start()  # the action was given one time: a second restart does not repeat it
    assert hub.send("GET", "/api/nodes")[1][0]["queued"] == 0
    with sqlite3.connect(away.root / ".runtime/journal.db") as journal:
        assert journal.execute("SELECT count(*) FROM runs").fetchone() == (1,)


def node(tmp_path: Path, store: Queue, ttl_s: int = 60) -> OutboundNode:
    (tmp_path / "token").write_text(token("node"))
    return OutboundNode("away", NodeTable(mode="outbound", token_ref=f"file://{tmp_path}/token", command_ttl_s=ttl_s), store)


def test_the_queue_file(tmp_path: Path) -> None:
    file = tmp_path / "queue.db"
    first = node(tmp_path, Queue(file), ttl_s=1)
    for path in ("/api/runs", "/api/rearm"):
        with pytest.raises(NodeError, match="waits in the queue"):
            first.call("POST", path, {"path": path}, seconds=0.01)
    with pytest.raises(NodeError, match="offline"):
        first.call("GET", "/api/runs", seconds=0.01)
    second = node(tmp_path, Queue(file))  # a second hub with the same file
    assert [item["path"] for item in second.take(lambda: False, 0)] == ["/api/runs", "/api/rearm"]
    assert first.take(lambda: False, 0) == []  # one time at most
    with pytest.raises(NodeError):
        first.call("POST", "/api/runs", {}, seconds=0.01)
    time.sleep(1.1)
    late = node(tmp_path, Queue(file))
    assert late.take(lambda: False, 0) == [] and late.status()["expired"] == 1 and late.status()["queued"] == 0
    with pytest.raises(NodeError):
        late.call("POST", "/api/runs", {}, seconds=0.01)
    with pytest.raises(NodeError):
        late.call("POST", "/api/kill-all", {}, seconds=0.01)
    assert [item["path"] for item in node(tmp_path, Queue(file)).take(lambda: False, 0)] == ["/api/kill-all"]  # it replaced the older action
    file.chmod(0o644)
    with pytest.raises(HubError, match="chmod 600"):
        Queue(file)
