"""Black-box harness: a mock API, a sandbox around the CLI, and a crash hook. No kernel code."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

SECRET = "s3cr3t/tok+en=="
TESTS = Path(__file__).parent
SIGKILL = getattr(signal, "SIGKILL", 9)  # on Windows, os.kill with 9 ends the process at once
KILLED = SIGKILL if sys.platform == "win32" else -SIGKILL  # the return code


def windows(home: Path) -> dict[str, str]:
    """The variables that Python needs on Windows, in addition to HOME."""
    return {"USERPROFILE": str(home), "SystemRoot": os.environ["SystemRoot"]} if sys.platform == "win32" else {}


class Hit(NamedTuple):
    method: str
    path: str
    key: str | None
    auth: str


class MockApi:
    """Idempotent HTTP server. The script gives the behavior of the next new mutations.

    ok: apply, 200. reject: do not apply, 400. lost: apply, then drop the connection.
    drop: do not apply, drop the connection.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.script: deque[str] = deque()
        self.seen: dict[str, tuple[int, dict[str, Any]]] = {}
        self.hits: list[Hit] = []
        self.applied: list[str] = []
        self.deleted: list[str] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def handle_any(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                reply = api.answer(self.command, self.path, self.headers.get("Idempotency-Key"),
                                   self.headers.get("Authorization") or "", raw)
                self.close_connection = True
                if reply is None:
                    return
                body = json.dumps(reply[1]).encode()
                self.send_response(reply[0])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, method: str, path: str, key: str | None, auth: str, raw: bytes) -> tuple[int, dict[str, Any]] | None:
        with self.lock:
            self.hits.append(Hit(method, path, key, auth))
            if method == "GET":
                return 200, {"path": path, "echo": auth}
            if key is not None and key in self.seen:
                return self.seen[key]
            action = self.script.popleft() if self.script else "ok"
            if action == "drop":
                return None
            if action == "reject":
                reply: tuple[int, dict[str, Any]] = (400, {"error": "rejected"})
            elif method == "POST":
                name = json.loads(raw)["name"]
                self.applied.append(name)
                reply = (200, {"id": name})
            else:
                self.deleted.append(path.rsplit("/", 1)[1])
                reply = (200, {})
            if key is not None:
                self.seen[key] = reply
            return None if action == "lost" else reply

    def mutations(self) -> int:
        return len(self.applied) + len(self.deleted)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Result(NamedTuple):
    code: int
    out: str
    err: str

    @property
    def json(self) -> dict[str, Any]:
        value = json.loads(self.out)
        assert isinstance(value, dict)
        return value


class Crash(NamedTuple):
    """Kill the process before or after the first matching journal transition."""

    method: str  # set_run, set_attempt, set_call, decide
    old: str | None
    new: str
    when: str  # before, after


def install_crash(crash: Crash) -> None:
    from unop.journal import Journal

    original = getattr(Journal, crash.method)

    def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
        if crash.method == "decide":
            granted = kwargs.get("granted", args[1] if len(args) > 1 else None)
            hit = ("GRANTED" if granted else "DENIED") == crash.new
        else:
            states = dict(zip(("id", "epoch", "old", "new"), args)) | kwargs
            hit = (states["old"], states["new"]) == (crash.old, crash.new)
        if hit and crash.when == "before":
            os.kill(os.getpid(), SIGKILL)
        result = original(self, *args, **kwargs)
        if hit:
            os.kill(os.getpid(), SIGKILL)
        return result

    setattr(Journal, crash.method, patched)


def child_main() -> None:
    """Child entry: argv[1] is the crash as JSON. The remaining arguments go to the CLI."""
    install_crash(Crash(*json.loads(sys.argv[1])))
    from unop.cli import main

    sys.exit(main(sys.argv[2:]))


HEADER = """\
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "sample"
# tools = ["create_item"]
# [tool.unop.connections.api]
# base_url = "{url}"
# methods = ["GET", "POST", "DELETE"]
# paths = ["/v1/*"]
# secret_ref = "env://UNOP_TEST_TOKEN"
{extra}# ///
from pydantic import BaseModel
from unop import Workflow
wf = Workflow()

@wf.undo("delete_item")
async def delete_item(ctx, data):
    await ctx.request("api", "DELETE", "/v1/items/" + data["id"], irreversible=True)

async def create(ctx, name):
    return await ctx.request("api", "POST", "/v1/items", undo="delete_item", json={{"name": name}})
"""


class Sandbox:
    """One workspace with a private HOME. The real operator store is never read or written."""

    def __init__(self, root: Path, api: MockApi) -> None:
        self.api = api
        self.home = root / "home"
        self.work = root / "work"
        self.workflow = self.work / "workflow.py"
        self.db = self.work / ".runtime" / "journal.db"
        self.policy = self.home / ".config" / "unop" / "policy.toml"
        self.policy.parent.mkdir(parents=True)
        self.work.mkdir()
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.home), "UNOP_TEST_TOKEN": SECRET,
            "PYTHONPATH": str(TESTS), "PYTHONDONTWRITEBYTECODE": "1",
            **windows(self.home),
        }

    def write(self, body: str, *, extra: str = "", accept: bool = True) -> None:
        self.workflow.write_text(HEADER.format(url=self.api.url, extra=extra) + body)
        if accept:
            self.accept()

    def accept(self) -> None:
        self._run([sys.executable, "-c", (
            "import pathlib, sys\nfrom unop import manifest, policy\n"
            "m = manifest.load(pathlib.Path(sys.argv[1]))\n"
            "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))"
        ), str(self.workflow)], check=True)

    def allow(self, post: str = "ask", delete: str = "allow", methods: str = '"GET", "POST", "DELETE"') -> None:
        self.policy.write_text(
            'tools = ["create_item"]\n[connections.api]\n'
            f'base_url = "{self.api.url}"\nmethods = [{methods}]\npaths = ["/v1/*"]\n'
            'secret_ref = "env://UNOP_TEST_TOKEN"\nallow_private_network = true\n'
            f'gates = {{ POST = "{post}", DELETE = "{delete}" }}\n')

    def _run(self, argv: list[str], check: bool = False) -> Result:
        done = subprocess.run(argv, cwd=self.work, env=self.env, capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        if "NotImplementedError" in done.stderr:
            raise NotImplementedError(done.stderr.strip().splitlines()[-1])
        assert not check or done.returncode == 0, done.stderr
        return Result(done.returncode, done.stdout, done.stderr)

    def cli(self, *args: str, crash: Crash | None = None) -> Result:
        if crash is None:
            return self._run([sys.executable, "-m", "unop.cli", *args])
        return self._run([sys.executable, "-c", "import support; support.child_main()", json.dumps(crash), *args])

    def run(self, crash: Crash | None = None) -> Result:
        return self.cli("run", str(self.workflow), "--json", crash=crash)

    def popen(self) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-m", "unop.cli", "run", str(self.workflow), "--json"],
                                cwd=self.work, env=self.env, text=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def rows(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        connection = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(sql, args).fetchall()
        finally:
            connection.close()

    def tamper(self, sql: str, *args: Any) -> None:
        connection = sqlite3.connect(self.db)
        with connection:
            assert connection.execute(sql, args).rowcount > 0
        connection.close()

    def short_approvals(self) -> None:
        with self.policy.open("a") as file:
            file.write("[limits]\napproval_ttl_s = 5\n")

    def wait_for_expiry(self) -> None:
        """An expiry time that is changed in the journal is refused. Thus wait for the real one."""
        time.sleep(max(0.0, self.rows("SELECT max(expires_at) AS at FROM approvals")[0]["at"] - time.time() + 0.1))

    def run_id(self) -> str:
        rows = self.rows("SELECT run_id FROM runs")
        assert len(rows) == 1
        return str(rows[0]["run_id"])

    def state(self, run_id: str) -> str:
        return str(self.rows("SELECT state FROM runs WHERE run_id = ?", run_id)[0]["state"])

    def calls(self, run_id: str) -> list[sqlite3.Row]:
        return self.rows("SELECT c.* FROM tool_calls c JOIN step_attempts a USING (attempt_id) "
                         "WHERE a.run_id = ? AND c.risk = 'mutate' ORDER BY c.rowid", run_id)

    def decide_all(self, *flags: str) -> None:
        for row in self.rows("SELECT approval_id FROM approvals WHERE state = 'PENDING'"):
            assert self.cli("approve", str(row["approval_id"]), *flags).code == 0

    def finish(self, run_id: str, *decision: str) -> str:
        """Approve and resume until the run is terminal. Return the final state."""
        for _ in range(8):
            state = self.state(run_id)
            if state in ("SUCCEEDED", "FAILED", "ROLLED_BACK", "ROLLBACK_FAILED"):
                return state
            self.decide_all(*decision)
            self.cli("resume", run_id, "--json")
        return self.state(run_id)

    def succeed(self) -> str:
        """Run the workflow to SUCCEEDED and return the run ID."""
        self.run()
        run_id = self.run_id()
        assert self.finish(run_id) == "SUCCEEDED"
        return run_id


def wait_until(condition: Any, process: subprocess.Popen[str], seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if process.poll() is not None:
            err = process.communicate()[1]
            if "NotImplementedError" in err:
                raise NotImplementedError(err.strip().splitlines()[-1])
            raise AssertionError(f"process stopped early: {err}")
        assert time.monotonic() < deadline, "timeout"
        time.sleep(0.05)
