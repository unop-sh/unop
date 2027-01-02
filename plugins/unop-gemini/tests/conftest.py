"""A scripted model server on the loopback interface, and a private project for the unop CLI. No network, no keys."""

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

WORKFLOW = '''\
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "note"
# runner = "{runner}"
# model = "test-model"
# tools = ["save_note"]
# ///
from pathlib import Path
from pydantic import BaseModel
from unop import Workflow

class Result(BaseModel):
    severity: int

wf = Workflow()

@wf.undo("delete_note")
async def delete_note(ctx, data):
    Path(data["path"]).unlink()

@wf.tool(risk="mutate", undo="delete_note")
async def save_note(ctx, text: str):
    with Path("note.txt").open("a") as file:
        file.write(text)
    return {{"path": "note.txt"}}

@wf.step("write")
async def write(ctx) -> Result:
    return await ctx.agent.run("Save a note.", output_type=Result, tools=["save_note"])
'''


class ModelServer:
    """Send the scripted replies in order. Keep each request body."""

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.headers: list[dict[str, str]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def do_POST(self) -> None:
                server.paths.append(self.path)
                server.headers.append(dict(self.headers))
                server.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                reply = server.script.pop(0)
                status, body = reply if isinstance(reply, tuple) else (200, reply)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def server() -> Iterator[ModelServer]:
    model = ModelServer()
    yield model
    model.http.shutdown()
    model.http.server_close()


class Project:
    """Run the CLI in new processes with a private HOME."""

    def __init__(self, root: Path, runner: str, env: dict[str, str], config: str = "") -> None:
        """config: more lines of the header."""
        self.root = root
        self.env = {"PATH": os.environ["PATH"], "HOME": str(root / "home")} | env
        policy = root / "home/.config/unop/policy.toml"
        policy.parent.mkdir(parents=True)
        policy.write_text('tools = ["save_note"]\n')
        (root / "workflow.py").write_text(WORKFLOW.format(runner=runner).replace("# ///\nfrom", f"{config}# ///\nfrom", 1))
        self.python("-c", "import pathlib\nfrom unop import manifest, policy\n"
                    "m = manifest.load(pathlib.Path('workflow.py'))\n"
                    "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))", code=0)

    def python(self, *args: str, code: int) -> str:
        done = subprocess.run([sys.executable, *args], cwd=self.root, env=self.env, capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        assert done.returncode == code, done.stdout + done.stderr
        return done.stdout

    def cli(self, *args: str, code: int = 0) -> str:
        return self.python("-m", "unop.cli", *args, code=code)

    def suspend_and_approve(self) -> None:
        """Suspend before the mutation. Then approve in a new process. The test resumes the run."""
        run = json.loads(self.cli("run", "workflow.py", "--json", code=75))
        assert not (self.root / "note.txt").exists()
        approvals = self.python("-c", "import sqlite3\nfor row in sqlite3.connect('.runtime/journal.db')"
                                ".execute('SELECT approval_id FROM approvals'): print(row[0])", code=0).split()
        assert len(approvals) == 1
        self.cli("approve", approvals[0])
        self.run_id = run["run_id"]


@pytest.fixture
def project(tmp_path: Path) -> Any:
    return lambda runner, env, config="": Project(tmp_path, runner, env, config)
