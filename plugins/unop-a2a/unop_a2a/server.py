"""The program unop-a2a-server: accepted workflows as one A2A 0.1 agent. It has no method that approves a call."""

import argparse
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from unop import isolate, policy, storage, system
from unop.defaults.secrets import Redactor
from unop.journal import Journal, Row
from unop.manifest import ManifestError, load
from unop.runtime import RunError

from . import CARD, MAX_ID, NOT_CANCELABLE, NOT_FOUND

# -P: a json.py in the workspace must not replace a module. The rest is unop.hooks.CLI: cli_name in the policy must not stop a child
CLI = (sys.executable, "-P", "-c", "import sys; from unop.cli import main; sys.exit(main(sys.argv[1:]))")
ENDPOINT = "/a2a"
MAX_BODY = 1024 * 1024
MAX_CONNECTIONS = 32
MAX_RUNS = 16
REQUEST_S = 60.0  # maximum time of one connection
START_S = 20.0  # maximum time to wait for the journal row of a new run
STOP_S = 10.0
COMMAND_S = 20.0
PARSE, REQUEST, METHOD, PARAMS, INTERNAL, NO_PUSH, UNSUPPORTED = -32700, -32600, -32601, -32602, -32603, -32003, -32004
STATES = {"RUNNING": "working", "WAITING_APPROVAL": "input-required", "PAUSED": "input-required", "NEEDS_OPERATOR": "input-required",
          "SUCCEEDED": "completed", "FAILED": "failed", "ROLLING_BACK": "working", "ROLLED_BACK": "failed", "ROLLBACK_FAILED": "failed"}
TEXTS = {"input-required": "The run waits for its operator. A client cannot continue or approve it.",
         "failed": "The run failed. Its operator can see the reason."}

type Id = Annotated[str, Field(min_length=1, max_length=MAX_ID)]


class SetupError(Exception):
    """An option or the token file is not valid."""


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TextPart(Strict):
    type: Literal["text"]
    text: str
    metadata: dict[str, Any] | None = None


class DataPart(Strict):
    type: Literal["data"]
    data: dict[str, Any]
    metadata: dict[str, Any] | None = None


class FileContent(Strict):
    name: str | None = None
    mimeType: str | None = None
    bytes: str | None = None
    uri: str | None = None


class FilePart(Strict):
    type: Literal["file"]
    file: FileContent
    metadata: dict[str, Any] | None = None


class Message(Strict):
    role: Literal["user", "agent"]
    parts: list[Annotated[TextPart | DataPart | FilePart, Field(discriminator="type")]] = Field(min_length=1)
    metadata: dict[str, Any] | None = None


class TaskParams(Strict):
    id: Id
    metadata: dict[str, Any] | None = None


class GetParams(TaskParams):
    historyLength: int | None = None  # not used: a task here has no history


class SendParams(GetParams):
    message: Message
    sessionId: Id | None = None
    acceptedOutputModes: list[str] | None = None  # not used: the example client of A2A 0.1 can send it
    pushNotification: Any = None


def _task(row: Row) -> dict[str, Any]:
    event = _event(row)
    state = "canceled" if row["state"] == "FAILED" and row["control"] == "kill" else STATES[row["state"]]
    status: dict[str, Any] = {"state": state}
    if state in TEXTS:
        status["message"] = {"role": "agent", "parts": [{"type": "text", "text": TEXTS[state]}]}
    task = {"id": event["id"], "status": status} | ({"sessionId": event["sessionId"]} if "sessionId" in event else {})
    output = json.loads(row["output"] or "null") if state == "completed" else None
    if output is not None:
        part = {"type": "data", "data": output} if isinstance(output, dict) else {
            "type": "text", "text": output if isinstance(output, str) else json.dumps(output)}
        task["artifacts"] = [{"name": "output", "index": 0, "parts": [part]}]
    return task


def _event(row: Row) -> dict[str, Any]:
    event = ((json.loads(row["input"] or "null") or {}).get("vars") or {}).get("event")
    return event if isinstance(event, dict) else {}


class Agent:
    """The workflows that the operator named, and the runs that came through this server. The run ID comes from the task ID, thus the journal is the only store."""

    def __init__(self, root: Path, files: Sequence[str], cli: Sequence[str] = CLI) -> None:
        self.root, self._cli = root.resolve(), cli
        self.named: dict[str, Path] = {}
        for name in files:
            file = (self.root / name).resolve()
            if not file.is_relative_to(self.root):
                raise SetupError(f"--workflow {name}: the file is not below {self.root}")
            try:
                manifest = load(file)
            except (ManifestError, OSError, ValueError) as error:
                raise SetupError(f"--workflow {name}: {error}") from error
            if manifest.name in self.named:
                raise SetupError(f"--workflow {name}: a different workflow also has the name {manifest.name}")
            self.named[manifest.name] = manifest.workflow_path
        self._reader = ThreadPoolExecutor(1, "journal")  # a SQLite connection belongs to one thread
        self._journal: Journal | None = None
        self._lock = threading.Lock()
        self._children: set[subprocess.Popen[str]] = set()
        self._closed = False

    def offered(self) -> dict[str, Path]:
        """The named workflows that the operator accepted. It reads the files again: a file that changed after the acceptance is not offered.

        shortcut: a file that changes between this check and the start of the child can run if an operator policy covers it.
        For a workflow that other users can write, a check in 'unop run' is necessary.
        """
        isolated = isolate.choose(policy.load_operator_layers(policy.operator_policy_paths()), False, None) is not None
        found = {}
        for name, file in self.named.items():
            try:
                manifest = load(file)
            except (ManifestError, OSError, ValueError):
                continue
            if manifest.name == name and policy.is_accepted(
                    policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest, isolated)):
                found[name] = file
        return found

    def card(self, url: str) -> dict[str, Any] | None:
        if not (skills := self.offered()):
            return None
        return {"name": "workflows", "url": url + ENDPOINT, "version": "1", "authentication": {"schemes": ["Bearer"]},
                "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
                "defaultInputModes": ["text", "data", "file"], "defaultOutputModes": ["text", "data"],
                "skills": [{"id": name, "name": name} for name in skills]}

    def _find(self, task_id: str) -> Row | None:
        def work() -> Row | None:
            if self._journal is None:
                if not storage.exists(self.root / ".runtime"):
                    return None
                self._journal = storage.journal(self.root / ".runtime")
            try:
                return self._journal.run(_run_id(task_id))
            except LookupError:
                return None

        row = self._reader.submit(work).result()
        ours = row and row["workflow_path"] in map(str, self.named.values()) and _event(row).get("id") == task_id
        return row if ours else None

    def get(self, params: GetParams) -> dict[str, Any]:
        if (row := self._find(params.id)) is None:
            raise RpcError(NOT_FOUND, "Task not found")
        return _task(row)

    def send(self, params: SendParams) -> dict[str, Any]:
        if params.pushNotification is not None:
            raise RpcError(NO_PUSH, "Push Notification is not supported")
        event = params.model_dump(include={"id", "sessionId", "message", "metadata"}, exclude_none=True)
        if row := self._find(params.id):
            if _event(row) != event:
                raise RpcError(UNSUPPORTED, "this task exists with a different message. A task takes one message")
            return _task(row)
        offered = self.offered()
        name = (params.metadata or {}).get("skill", next(iter(offered)) if len(offered) == 1 else None)
        if not isinstance(name, str) or name not in offered:
            raise RpcError(PARAMS, "set metadata.skill to the id of a skill in the agent card")
        with self._lock:
            if self._closed or len(self._children) >= MAX_RUNS:
                raise RpcError(INTERNAL, "too many active runs. Try again later")
            child = subprocess.Popen([*self._cli, "run", str(offered[name]), "--json", "--run-id", _run_id(params.id), "--vars", "-", "--as", "a2a"],
                                     cwd=self.root, encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, **system.GROUP)
            self._children.add(child)
        # The message is data: ctx.vars["event"], as for a webhook or a trigger. The operator sees stderr of the run.
        threading.Thread(target=self._wait, args=(child, json.dumps({"event": event}))).start()
        deadline = time.monotonic() + START_S
        while True:
            ended = child.poll() is not None or time.monotonic() > deadline  # before the look: the child can write the row and end
            if row := self._find(params.id):
                return _task(row)
            if ended:
                raise RpcError(INTERNAL, "the run did not start. The operator of this server can see the reason")
            time.sleep(0.05)

    def _wait(self, child: subprocess.Popen[str], text: str) -> None:
        child.communicate(text)
        with self._lock:
            self._children.discard(child)

    def _command(self, *args: str) -> int:
        try:
            return subprocess.run([*self._cli, *args, "--as", "a2a"], cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  timeout=COMMAND_S, **system.GROUP).returncode
        except subprocess.TimeoutExpired:
            return 1

    def cancel(self, params: TaskParams) -> dict[str, Any]:
        """Kill the run. It undoes nothing. A run that no process owns needs 'resume' to close: after a kill, that starts no call."""
        row, open_states = self._find(params.id), ("RUNNING", "WAITING_APPROVAL", "PAUSED")
        if row is None:
            raise RpcError(NOT_FOUND, "Task not found")
        if row["state"] not in open_states:  # NEEDS_OPERATOR: a person must look at the target system first
            raise RpcError(NOT_CANCELABLE, "Task cannot be canceled")
        if self._command("kill", row["run_id"]):
            raise RpcError(INTERNAL, "the run did not stop")
        deadline = time.monotonic() + STOP_S
        while (row := self._find(params.id) or row)["state"] in open_states and time.monotonic() < deadline:
            if row["state"] != "RUNNING" and row["control"] == "kill":  # without the kill, 'resume' would continue the run
                self._command("resume", row["run_id"], "--json")
            time.sleep(0.1)
        return _task(row)

    def close(self) -> None:
        """Interrupt the children, as Ctrl-C does. A run that has no end stays resumable."""
        with self._lock:
            self._closed = True
            children = list(self._children)
        for child in children:
            system.stop_tree(child.pid, force=False)
        deadline = time.monotonic() + STOP_S
        for child in children:
            try:
                child.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                system.stop_tree(child.pid, force=True)
        self._reader.submit(lambda: self._journal.close() if self._journal else None).result()
        self._reader.shutdown()


def _run_id(task_id: str) -> str:
    return "a2a-" + hashlib.sha256(task_id.encode()).hexdigest()[:48]


def _constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def answer(agent: Agent, raw: bytes) -> dict[str, Any]:
    """Do one JSON-RPC request, without HTTP. The caller checked the token."""
    key: Any = None
    try:
        try:
            body = json.loads(raw, parse_constant=_constant)
        except (ValueError, RecursionError):
            raise RpcError(PARSE, "Invalid JSON payload") from None
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or type(body.get("id")) not in (str, int) or not isinstance(body.get("method"), str):
            raise RpcError(REQUEST, "send one JSON-RPC 2.0 request with jsonrpc, id, method, and params")
        key = body["id"]
        try:
            match body["method"]:
                case "tasks/send":
                    result = agent.send(SendParams.model_validate(body.get("params")))
                case "tasks/get":
                    result = agent.get(GetParams.model_validate(body.get("params")))
                case "tasks/cancel":
                    result = agent.cancel(TaskParams.model_validate(body.get("params")))
                case _:
                    raise RpcError(METHOD, "Method not found. This server has tasks/send, tasks/get, and tasks/cancel of A2A 0.1")
        except ValidationError as error:
            first = error.errors()[0]
            raise RpcError(PARAMS, f"{'.'.join(map(str, first['loc']))[:200]}: {first['msg'][:200]}") from None
        return {"jsonrpc": "2.0", "id": key, "result": result}
    except RpcError as error:
        return {"jsonrpc": "2.0", "id": key, "error": {"code": error.code, "message": str(error)}}
    except Exception as error:  # the client gets no detail
        print(f"unop-a2a-server: {type(error).__name__}: {error}", file=sys.stderr)
        return {"jsonrpc": "2.0", "id": key, "error": {"code": INTERNAL, "message": "Internal error"}}


def token(directory: Path) -> str:
    """Return the token of this program. Create it at the first start."""
    path = directory / "a2a.token"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if not system.WINDOWS and path.stat().st_mode & 0o077:
            raise SetupError(f"other users can read {path}. Use chmod 600, or delete it to get a new token") from None
        value = path.read_text(encoding="utf-8").strip()
        if len(value) < 32:
            raise SetupError(f"{path} has no valid token. Delete it to get a new token") from None
        return value
    value = secrets.token_urlsafe(32)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(value + "\n")
    return value


class Server(ThreadingHTTPServer):
    daemon_threads = True
    server_bind = TCPServer.server_bind  # HTTPServer also looks up the name of the computer: without reverse DNS, that can take 35 s

    def __init__(self, port: int, agent: Agent, token_: str, host: str = "127.0.0.1", url: str = "") -> None:
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), Handler)
        self.port, self.agent, self.token, self.url = int(self.server_address[1]), agent, token_, url
        self.redactor = Redactor([token_])
        name = f"[{host}]" if ":" in host else host
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"{name}:{self.port}", *([urlsplit(url).netloc] if url else [])}
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exception()
        if not isinstance(error, OSError):  # the client closed the connection
            print(f"unop-a2a-server: {type(error).__name__}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    """GET /.well-known/agent.json without a token, and POST /a2a with a bearer token. There is no cookie."""

    server: Server
    timeout = 10
    server_version = "a2a"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self._timer = threading.Timer(REQUEST_S, self._cut)  # timeout is for one read: a slow client could stay for a long time
        self._timer.daemon = True
        self._timer.start()

    def finish(self) -> None:
        self._timer.cancel()
        super().finish()

    def _cut(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def log_message(self, format: str, *args: Any) -> None: ...

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def _handle(self) -> None:
        try:
            status, value = self._answer()
        except OSError:
            raise
        except Exception as error:  # for example, the operator policy is not valid
            print(f"unop-a2a-server: {type(error).__name__}: {error}", file=sys.stderr)
            status, value = 500, {"error": "internal error"}
        body = json.dumps(self.server.redactor.clean(value)).encode()
        self.send_response(status)
        for name, text in {"Content-Type": "application/json", "Content-Length": str(len(body)), "Cache-Control": "no-store",
                           "X-Content-Type-Options": "nosniff", **({"WWW-Authenticate": "Bearer"} if status == 401 else {})}.items():
            self.send_header(name, text)
        self.end_headers()
        self.wfile.write(body)

    def _answer(self) -> tuple[int, Mapping[str, Any]]:
        host = self.headers.get("Host")
        if host not in self.server.hosts:
            return 421, {"error": "the Host header is not permitted"}
        if (origin := self.headers.get("Origin")) and origin not in {f"{scheme}://{name}" for name in self.server.hosts for scheme in ("http", "https")}:
            return 403, {"error": "the Origin header is not permitted"}
        if self.command == "GET" and self.path == f"/{CARD}":
            card = self.server.agent.card(self.server.url or f"http://{host}")
            return (200, card) if card else (404, {"error": "this server offers no workflow"})
        scheme, _, value = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(value.strip().encode(), self.server.token.encode()):
            return 401, {"error": "send the bearer token"}
        if self.path != ENDPOINT:
            return 404, {"error": f"no such address. Use {ENDPOINT}"}
        if self.command != "POST":
            return 405, {"error": "use POST"}
        length = self.headers.get("Content-Length") or ""
        if not (length.isascii() and length.isdigit()) or len(length) > 9 or int(length) > MAX_BODY:
            return 413, {"error": f"a Content-Length of at most {MAX_BODY} is necessary"}
        return 200, answer(self.server.agent, self.rfile.read(int(length)))


def _url(text: str) -> str:
    try:
        policy.origin(text)
        parts = urlsplit(text)
    except ValueError:
        parts = urlsplit("")
    if not parts.netloc or parts.path not in ("", "/") or parts.query:
        raise argparse.ArgumentTypeError("use an origin, such as https://agents.example.com")
    return f"{parts.scheme}://{parts.netloc}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-a2a-server", description="Offer accepted workflows of one workspace to A2A 0.1 clients. Stop with Ctrl-C.")
    parser.add_argument("--root", type=Path, default=Path(), help="workspace directory. Default: this directory")
    parser.add_argument("--workflow", action="append", default=[], metavar="FILE",
                        help="offer this workflow, relative to --root. You can repeat this option. Default: offer nothing")
    parser.add_argument("--port", type=int, default=7110, help="default: %(default)s")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on. Default: 127.0.0.1")
    parser.add_argument("--url", type=_url, help="public origin of your TLS proxy, for the agent card and the Host header")
    args = parser.parse_args(argv)
    directory = Path.home() / ".config/unop"
    try:
        agent = Agent(args.root, args.workflow)
        offered = agent.offered()
        server = Server(args.port, agent, token(directory), args.host, args.url or "")
    except (SetupError, policy.PolicyError, RunError, OSError, OverflowError) as error:
        print(f"unop-a2a-server: {error}", file=sys.stderr)
        return 1

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    for name, file in agent.named.items():
        if name not in offered:
            print(f"unop-a2a-server: {name} is not offered. First accept it: unop check {file} --accept", file=sys.stderr)
    if not args.workflow:
        print("unop-a2a-server: nothing is offered. Name a workflow with --workflow FILE", file=sys.stderr)
    address = f"[{args.host}]" if ":" in args.host else args.host
    print(f"unop-a2a-server: http://{address}:{server.port}/{CARD}\nunop-a2a-server: the token is in {directory}/a2a.token", file=sys.stderr, flush=True)
    # A signal must not interrupt the hand-over of a connection: that can lose it. The main thread only waits.
    work = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        with contextlib.suppress(KeyboardInterrupt):
            work.start()
            while work.is_alive():
                work.join(1)
    finally:
        for number in (signal.SIGINT, signal.SIGTERM):  # a second signal must not leave a child without a parent
            signal.signal(number, signal.SIG_IGN)
        server.shutdown()
        server.server_close()
        agent.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
