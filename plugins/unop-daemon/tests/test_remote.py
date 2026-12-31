"""unop-remote as a program, with a real daemon and a real hub."""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from unop_daemon import remote

pytest.importorskip("unop_access")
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
TOKENS = {name.upper(): f"token-of-{name}-" + "0123456789" * 3 for name in ("alice", "bob")}
USERS = '[users.alice]\ntoken_ref = "env://ALICE"\nrole = "admin"\n[users.bob]\ntoken_ref = "env://BOB"\nrole = "viewer"\n'


class Laptop:
    """One HOME of a person."""

    def __init__(self, home: Path, user: str = "ALICE") -> None:
        self.home, self.user = home, user
        home.mkdir()
        self.file = home / ".config/unop/remotes.toml"

    def __call__(self, *arguments: str, code: int = 0, stdin: str = "", **env: str) -> str:
        done = subprocess.run([sys.executable, "-m", "unop_daemon.remote", *arguments], input=stdin, capture_output=True, text=True, timeout=60, env={
            "HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), "TOKEN": TOKENS[self.user], **env})
        assert done.returncode == code, done.stdout + done.stderr
        leases = re.findall(r"unop_lease_[\w-]+", self.file.read_text()) if self.file.exists() else []
        assert not any(secret in done.stdout + done.stderr for secret in (*TOKENS.values(), *leases))
        return done.stdout + done.stderr

    def connect(self, url: str, label: str, *more: str) -> str:
        return self("connect", url, "--label", label, "--token-ref", "env://TOKEN", *more)

    @property
    def session(self) -> str:
        return str(tomllib.loads(self.file.read_text())["remotes"]["default"]["session_id"])


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Callable[..., str]]:
    """Start a server. Return its address."""
    made: list[subprocess.Popen[str]] = []

    def begin(module: str, file: str, text: str, *more: str) -> str:
        home = tmp_path / module
        (home / ".config/unop").mkdir(parents=True)
        (home / "work").mkdir()
        (home / "work/ask.py").write_text(FLOW)
        (home / ".config/unop/policy.toml").write_text('tools = ["note"]\n')
        (home / ".config/unop" / file).write_text(text)
        process = subprocess.Popen([sys.executable, "-m", module, "--port", "0", *more], cwd=home / "work", text=True, stderr=subprocess.PIPE, env={
            "HOME": str(home), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), **TOKENS})
        made.append(process)
        assert process.stderr
        line = process.stderr.readline()
        assert "://127.0.0.1:" in line, line + process.stderr.read()
        threading.Thread(target=process.stderr.read, daemon=True).start()
        return line.split()[1].removesuffix("/login")

    yield begin
    for process in reversed(made):
        process.send_signal(signal.SIGTERM)
        process.wait(20)


def until[T](condition: Callable[[], T], seconds: float = 30) -> T:
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "timeout"
        time.sleep(0.1)
    return value


def post_run(url: str, base: str) -> str:

    request = urllib.request.Request(f"{url}{base}/runs", json.dumps({"path": "ask.py"}).encode(), {"Authorization": f"Bearer {TOKENS['ALICE']}"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return str(json.load(reply)["run_id"])


@pytest.mark.parametrize("through_hub", [False, True])
def test_a_laptop_works_with_a_server(start: Any, tmp_path: Path, through_hub: bool) -> None:
    url, base = start("unop_daemon.server", "daemon.toml", USERS), "/api"
    if through_hub:
        url, base = start("unop_hub", "hub.toml", f'{USERS}[nodes.one]\nurl = "{url}"\ntoken_ref = "file://{tmp_path}/unop_daemon.server/.config/unop/daemon.token"\n'), "/api/nodes/one"
    ann = Laptop(tmp_path / "ann")
    begin = time.monotonic()
    assert "as alice (admin)" in ann.connect(url, "Ann's laptop é 💻", "--ttl", "2h")
    assert "No runs yet" in ann("runs")
    assert "Disconnected" in ann("disconnect")
    assert time.monotonic() - begin < 15
    assert ann.file.stat().st_mode & 0o777 == 0o600 and "no profile default" in ann("runs", code=1)

    ann.connect(url, "laptop")
    if through_hub:
        until(lambda: "1 of 1 answer" in ann("status"))
    run = post_run(url, base)
    text = until(lambda: "1 open" in (seen := ann("status")) and seen)
    assert "alice (admin)" in text and run in ann("runs")
    follow = subprocess.Popen([sys.executable, "-m", "unop_daemon.remote", "logs", "-f", run], stdout=subprocess.PIPE, text=True, env={
        "HOME": str(ann.home), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)})
    approval = re.findall(r"^(\S+) +ask ", text, re.M)[-1]
    assert "Approved" in ann("approve", approval)
    out, _ = follow.communicate(timeout=40)
    assert follow.returncode == 0 and "run.SUCCEEDED" in out and out.count("approval.GRANTED") == 1
    assert run in ann("rollback", run) and "ROLL" in until(lambda: "ROLL" in (seen := ann("runs")) and seen)
    second = post_run(url, base)
    waiting = until(lambda: "1 open" in (seen := ann("status")) and seen)
    assert "Denied" in ann("approve", re.findall(r"^(\S+) +ask ", waiting, re.M)[-1], "--deny") and "run." in ann("logs", second)
    if not through_hub:
        assert "does not exist" in ann("logs", "absent", code=1)


def test_the_kill_switch_of_an_admin(start: Any, tmp_path: Path) -> None:
    url = start("unop_daemon.server", "daemon.toml", USERS)
    ann, bob, tablet = Laptop(tmp_path / "ann"), Laptop(tmp_path / "bob", "BOB"), Laptop(tmp_path / "tablet", "BOB")
    ann.connect(url, "ann-1")
    bob.connect(url, "bob-1")
    tablet.connect(url, "bob-2")
    assert "bob-2" in bob("sessions") and "ann-1" not in bob("sessions") and "bob-1" in ann("sessions")
    for command in (("revoke-user", "alice"), ("revoke-all",), ("revoke", ann.session)):
        assert "alice" in bob(*command, code=1) or "bob" in bob(*command, code=1)
    ann("runs")
    assert "1 session ended" in ann("revoke", bob.session) and "your session has ended" in bob("runs", code=1)
    tablet("runs")
    bob.connect(url, "bob-3")  # the ended lease of this profile is no problem
    assert "2 sessions ended" in ann("revoke-user", "bob") and "has ended" in bob("runs", code=1) and "has ended" in tablet("runs", code=1)
    bob.connect(url, "bob-4")
    assert "2 sessions ended" in ann("revoke-all")
    assert "has ended" in ann("runs", code=1) and "has ended" in bob("runs", code=1)
    assert "Disconnected" in ann("disconnect") and "remotes." not in ann.file.read_text()


def test_profiles_and_disconnect_all(start: Any, tmp_path: Path) -> None:
    url = start("unop_daemon.server", "daemon.toml", USERS)
    ann, phone, bob = Laptop(tmp_path / "ann"), Laptop(tmp_path / "phone"), Laptop(tmp_path / "bob", "BOB")
    ann.connect(url, "one")
    ann.connect(url, "two", "--profile", "staging")
    phone.connect(url, "three")
    bob.connect(url, "four")
    assert ann("sessions", "--remote", "staging").count("this computer") == 1
    assert re.search(r"two .*this computer", ann("--remote", "staging", "sessions")) and re.search(r"two .*this computer", ann("sessions", UNOP_REMOTE="staging"))
    assert "Saved profiles: default, staging" in ann("runs", "--remote", "other", code=1)
    ann.connect(url, "one-b")  # a new lease for a profile ends the earlier one
    assert " one " not in ann("sessions") and "one-b" in ann("sessions")
    assert "All your sessions" in ann("disconnect", "--all")
    assert "has ended" in ann("runs", "--remote", "staging", code=1) and "has ended" in phone("runs", code=1)
    bob("runs")
    assert "lowercase" in bob("--remote", "x y", "runs", code=2)
    # from stdin, without --token-ref
    assert "Connected" in phone("connect", url, "--label", "pipe", stdin=TOKENS["ALICE"] + "\n")


def test_no_token_goes_through_a_network_without_tls(tmp_path: Path) -> None:
    ann = Laptop(tmp_path / "ann")
    for url in ("http://unop.example.com", "http://192.0.2.7:7070", "http://127.0.0.1.example.com", "http://localhost@192.0.2.7"):
        text = ann("connect", url, "--label", "x", "--token-ref", "env://ABSENT", code=1)
        assert "clear text" in text or "must have the form" in text, url  # refused before it reads the token
    for url in ("ftp://a", "https://", "https://a/path", "https://a?x=1", "https://user:pw@a", "https://a:99999", "unop.example.com"):
        ann("connect", url, "--label", "x", "--token-ref", "env://ABSENT", code=1)
    assert "ABSENT is not available" in ann("connect", "http://127.0.0.1:1", "--label", "x", "--token-ref", "env://ABSENT", code=1)
    assert remote.address("http://192.0.2.7:7070/", True) == "http://192.0.2.7:7070" and remote.address("http://[::1]:7070", False) == "http://[::1]:7070"
    ann.file.parent.mkdir(parents=True, exist_ok=True)
    ann.file.write_text('[remotes.default]\nurl = "http://192.0.2.7"\ntoken = "unop_lease_x"\nsession_id = "sess-1"\n')
    assert "chmod 600" in ann("runs", code=1)
    ann.file.chmod(0o600)
    assert "clear text" in ann("runs", code=1)  # also for a changed file


def test_https_with_a_private_certificate(start: Any, tmp_path: Path) -> None:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "2", "-subj", "/CN=unop test", "-addext",
                    "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert], check=True, capture_output=True)
    key.chmod(0o600)
    url = start("unop_daemon.server", "daemon.toml", USERS, "--tls-cert", str(cert), "--tls-key", str(key))
    ann = Laptop(tmp_path / "ann")
    assert url.startswith("https://") and "certificate" in ann("connect", url, "--label", "x", "--token-ref", "env://TOKEN", code=1) and not ann.file.exists()
    ann.connect(url, "x", "--tls-ca", str(cert))
    assert "No runs yet" in ann("runs") and "Disconnected" in ann("disconnect")  # the profile keeps the CA
    assert "gives no answer" in ann("connect", url.replace("https", "http"), "--label", "x", "--token-ref", "env://TOKEN", code=1)


def test_a_hostile_server(tmp_path: Path) -> None:
    seen: list[str] = []
    evil = "\x1b[2J\u202e\x00"

    class Handler(BaseHTTPRequestHandler):
        def reply(self) -> None:
            seen.append(f"{self.command} {self.path}")
            body = json.dumps({"token": "unop_lease_" + "a" * 40, "session_id": "sess-1", "expires_at": time.time() + 60.5, "user": evil, "roles": [evil]} if self.command == "POST" else [
                {"run_id": evil, "state": evil, "created_at": 1e300, "workflow": evil}]).encode()
            self.send_response(302 if self.path.startswith("/api/sessions/") else 201)
            self.send_header("Location", "/stolen")
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_DELETE = reply

        def log_message(self, *_: object) -> None: ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ann = Laptop(tmp_path / "ann")
    text = ann.connect(f"http://127.0.0.1:{server.server_port}", "x") + ann("runs")
    assert "\x1b" not in text and "\u202e" not in text and "\\u001b" in text
    kept = ann.file.read_text()
    assert "did NOT end" in ann("disconnect", code=1) and ann.file.read_text() == kept and "GET /stolen" not in seen
    server.shutdown()
    server.server_close()
    assert "did NOT end" in ann("disconnect", code=1)  # no answer: the lease can still be alive
    assert ann.file.read_text() == kept
