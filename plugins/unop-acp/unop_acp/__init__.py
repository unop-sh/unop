"""AgentRunner for a harness that speaks the Agent Client Protocol (ACP), version 1. It uses the standard library only.

unop is the ACP client. The harness gets the tools of the step from an MCP server in session/new. This server is
bridge.py, which the harness starts. It copies each message to a private socket of this process, and _Session answers.
A mutating tool always goes back to the kernel as AgentSuspended. The harness waits in the meantime. If this process
ends, resume() starts the harness again and tells it which calls are done.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, Invoke, Json, RunnerCapabilities, RunnerSpec, ToolCall, ToolSpec
from unop.defaults.secrets import LocalSecretProvider, Redactor

VERSION = "1"  # change this when the prompts or the continuation change: the journal pins it
PROTOCOL = 1  # the major version of ACP
# shortcut: the MCP versions with an initialize handshake, add server/discover when a harness drops them
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2024-11-05")
MODEL = "harness"
TIMEOUT_S = 600
CANCEL_S = 2.0  # the wait for the answer to session/cancel
EXIT_S = 1.0  # the wait after the end of stdin, and again after SIGTERM
SEND_S = 30
MAX_LINE = 8 * 1024 * 1024
MAX_TOOL_LINE = 1024 * 1024
MAX_MESSAGES = 100_000
MAX_CALLS = 200
MAX_OUTPUT = 4 * 1024 * 1024
REASONS = {"max_tokens", "max_turn_requests", "refusal", "cancelled"}
DENIED = "The user did not approve this call."


class AcpError(Exception):
    """The harness is not usable, or it broke the protocol."""


class ReplyError(AcpError):
    """The harness answered a request with an error."""


class AcpRunner:
    """The harness of [plugins.acp]: a command that this runner starts, or the Unix socket of a harness that runs already."""

    def __init__(self, *, command: Sequence[str] = (), socket: str = "", cwd: str = "", env: Mapping[str, str] = {},
                 bridge: Sequence[str] = (), timeout_s: float = TIMEOUT_S) -> None:
        """env: all variables of the harness. bridge: the command for bridge.py where the harness runs. timeout_s: between two tool calls."""
        if sys.platform == "win32":
            raise ValueError("this runner needs Unix sockets. It does not run on Windows")
        if any(isinstance(value, str) or not all(isinstance(item, str) for item in value) for value in (command, bridge)):
            raise ValueError("command and bridge must be a list of texts")
        if bool(command) == bool(socket):
            raise ValueError("set command or socket in [plugins.acp] of the operator policy")
        if not os.path.isabs(cwd) or (socket and not os.path.isabs(socket)):
            raise ValueError("cwd, and socket if you use it, must be an absolute path")
        if socket and env:
            raise ValueError("env has no effect with socket: a different program starts the harness")
        if not 0 < timeout_s < float("inf"):  # False for nan
            raise ValueError("timeout_s must be a number of more than 0")
        self.command, self.socket, self.cwd, self.env, self.timeout_s = list(command), socket, cwd, dict(env), timeout_s
        self.bridge = list(bridge) or [sys.executable, "-I", str(Path(__file__).with_name("bridge.py"))]
        self._parked: dict[str, _Session] = {}  # harnesses that wait for the result of a mutation
        self._guards: set[asyncio.Task[None]] = set()

    def spec(self, model: str | None) -> RunnerSpec:
        harness = hashlib.sha256(json.dumps([self.command, self.socket, self.cwd]).encode()).hexdigest()[:16]  # an argument can be private
        return RunnerSpec("acp", VERSION, model or MODEL, {"harness": harness}, RunnerCapabilities("best_effort", False, "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        if req.spec.model != MODEL:
            raise ValueError("ACP has no model names. Remove the model from the workflow, and set it in the harness")
        session = _Session(self, req.tools)
        state: dict[str, Any] = {"done": [], "steers": len(req.steers)}
        return await self._drive(req, session, state, invoke, [req.prompt, *req.context, *req.steers, *_form(req)])

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        call, session = ToolCall(**state.pop("call")), self._parked.pop(state["key"], None)
        try:
            value = await invoke(call) if decisions.get(call.id) else DENIED
        except BaseException:
            if session:
                await session.close()
            raise
        done = {"tool": call.tool, "args": call.args, "result": value}
        state["done"].append(done)
        steers, state["steers"] = req.steers[state["steers"]:], len(req.steers)
        if session and session.usable():
            if not await session.answer(call.id, value, steers):  # the harness did not wait for the decision
                session.claims.append(done)
                session.untold += [_report([done]), *steers]
            return await self._drive(req, session, state, invoke)
        if session:
            await session.close()
        session = _Session(self, req.tools, state["session"])
        session.claims = list(state["done"])
        return await self._drive(req, session, state, invoke, [_report(state["done"]), *_form(req)], [req.prompt, *req.context, *req.steers], steers)

    async def _drive(self, req: AgentRequest, session: "_Session", state: dict[str, Any], invoke: Invoke,
                     texts: Sequence[str] = (), first: Sequence[str] = (), later: Sequence[str] = ()) -> AgentDone | AgentSuspended:
        """Follow the harness to its answer or to a mutation. first is for a new session, and later is for a loaded one."""
        parked = False
        try:
            if texts:
                await session.open()
                await session.prompt([*later, *texts] if session.loaded else [*first, *texts])
            read_only = {tool.name for tool in req.tools if tool.risk == "read"}
            while True:
                try:
                    call = await asyncio.wait_for(session.calls.get(), self.timeout_s)
                except TimeoutError:
                    raise AcpError(f"the harness did not call a tool and did not finish in {self.timeout_s:g} s") from None
                if call is None:
                    if session.finish():
                        return AgentDone(session.output(req.output_type), session.name, {})
                    texts, session.untold = session.untold, []
                    await session.prompt(texts)
                elif not session.waits(call.id):
                    continue  # the harness cancelled this call before it had an effect
                elif call.tool in read_only:
                    await session.answer(call.id, await invoke(call))
                elif claim := next((done for done in session.claims if (done["tool"], done["args"]) == (call.tool, call.args)), None):
                    session.claims.remove(claim)
                    await session.answer(call.id, claim["result"])
                else:
                    key = secrets.token_hex(8)
                    self._parked[key], parked = session, True
                    guard = asyncio.create_task(self._guard(key, asyncio.current_task()))
                    self._guards.add(guard)
                    guard.add_done_callback(self._guards.discard)
                    return AgentSuspended(json.dumps(state | {"key": key, "session": session.id, "call": call._asdict()}).encode(), [call])
        finally:
            if not parked:
                await session.close()

    async def _guard(self, key: str, step: "asyncio.Task[Any] | None") -> None:
        """The kernel does not tell a runner that a run suspends or that a call is refused. Thus the end of the step ends the harness."""
        try:
            if step:
                await asyncio.wait({step})
        finally:
            if session := self._parked.pop(key, None):
                await session.close()


class _Peer:
    """Newline-delimited JSON-RPC on one stream."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, redactor: Redactor) -> None:
        self.reader, self.writer, self._redactor, self._count = reader, writer, redactor, 0

    async def receive(self) -> dict[str, Any] | None:
        try:
            line = await self.reader.readline()
        except ValueError:
            raise AcpError("the harness sent a line that is too large") from None
        if not line:
            return None
        self._count += 1
        if self._count > MAX_MESSAGES:
            raise AcpError(f"the harness sent more than {MAX_MESSAGES} messages")
        try:
            message = self._redactor.clean(json.loads(line))  # the kernel does not know the secrets of [plugins.acp]
        except (ValueError, RecursionError):
            message = None
        if not isinstance(message, dict):
            raise AcpError("the harness sent a line that is not a JSON-RPC message")
        return message

    def write(self, **message: Any) -> None:
        self.writer.write(json.dumps({"jsonrpc": "2.0"} | message).encode() + b"\n")

    async def send(self, **message: Any) -> None:
        self.write(**message)
        await asyncio.wait_for(self.writer.drain(), SEND_S)


class _Session:
    """One harness process, its ACP session, and the MCP server with the tools of the step."""

    def __init__(self, runner: AcpRunner, tools: Sequence[ToolSpec], load: str = "") -> None:
        self._runner, self._tools, self._load = runner, {tool.name: tool for tool in tools}, load
        self.id, self.name, self.loaded = "", "acp", False
        self.calls: asyncio.Queue[ToolCall | None] = asyncio.Queue()  # None: the turn ended
        self.claims: list[dict[str, Any]] = []  # done mutations: an identical call gets this result and has no second effect
        self.untold: list[str] = []  # texts for the next turn
        self._text: list[str] = []
        self._size = self._number = self._made = 0
        self._waiting: dict[Any, asyncio.Future[Any]] = {}
        self._turn: asyncio.Future[Any] | None = None
        self._open: dict[str, tuple[_Peer, Any]] = {}  # tool calls without an answer: the connection and the ID of the harness
        self._links: set[asyncio.Task[Any]] = set()
        self._connected = self._warned = self._cut = self._cancelled = self._late = False
        self._secret = secrets.token_hex(32)
        self._redactor = Redactor([])
        self._folder: Path | None = None
        self._server: asyncio.Server | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._peer: _Peer | None = None
        self._reader: asyncio.Task[None] | None = None
        self._lost: AcpError | None = None

    # Start and stop.

    async def open(self) -> None:
        runner, servers = self._runner, []
        env = self._environment()
        if self._tools:
            self._folder = Path(tempfile.mkdtemp(prefix="unop-acp-"))  # only this user can open it
            path = self._folder / "s"
            try:
                self._server = await asyncio.start_unix_server(self._serve, path, limit=MAX_TOOL_LINE)
            except OSError as error:  # the system permits about 100 characters
                raise AcpError(f"cannot make the socket {path}: {error}. Set TMPDIR to a shorter path, such as /tmp") from None
            path.chmod(0o600)
            servers.append({"name": "unop", "command": runner.bridge[0], "args": [*runner.bridge[1:], str(path)],
                            "env": [{"name": "UNOP_ACP_SECRET", "value": self._secret}]})
        if runner.command:
            # The stderr of a harness can have prompts and secrets. A person can run the command to see it.
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *runner.command, cwd=runner.cwd, env=env, limit=MAX_LINE, start_new_session=True,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            except OSError as error:
                raise AcpError(f"cannot start the harness {runner.command[0]} in cwd = {runner.cwd}: {error.strerror}. Check command and cwd in [plugins.acp]") from None
            assert self._process.stdout and self._process.stdin
            self._peer = _Peer(self._process.stdout, self._process.stdin, self._redactor)
        else:
            try:
                self._peer = _Peer(*await asyncio.open_unix_connection(runner.socket, limit=MAX_LINE), self._redactor)
            except OSError as error:
                raise AcpError(f"no connection to the socket {runner.socket}: {error}. Check socket in [plugins.acp]") from None
        self._reader = asyncio.create_task(self._read())
        found = await self._ask("initialize", {
            "protocolVersion": PROTOCOL, "clientInfo": {"name": "unop", "version": VERSION},
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        if found.get("protocolVersion") != PROTOCOL:
            raise AcpError(f"the harness does not support version {PROTOCOL} of ACP")
        info = found.get("agentInfo") or {}
        self.name = f"{info.get('name', 'acp')} {info.get('version', '')}".strip()[:200]
        setup = {"cwd": runner.cwd, "mcpServers": servers}
        if self._load and (found.get("agentCapabilities") or {}).get("loadSession") is True:
            with contextlib.suppress(ReplyError):  # the harness does not have the session now: use a new one
                await self._ask("session/load", {"sessionId": self._load} | setup)
                self.id, self.loaded = self._load, True
        if not self.loaded:
            id = (await self._ask("session/new", setup)).get("sessionId")
            if not isinstance(id, str) or not 0 < len(id) <= 1000:
                raise AcpError("the harness did not return a usable session ID")
            self.id = id

    def _environment(self) -> dict[str, str]:
        env, private = dict(self._runner.env), []
        for name, value in env.items():
            scheme, found, _ = value.partition("://")
            if found and scheme not in ("http", "https"):
                if scheme not in ("env", "file"):
                    raise ValueError(f"[plugins.acp] env {name}: use a text, env://NAME, or file:///path")
                env[name] = LocalSecretProvider().resolve(value, origin="acp")
                private.append(env[name])
        self._redactor = Redactor([value for value in private if len(value) >= 6])  # the removal of a short value damages ordinary text
        return env

    async def close(self) -> None:
        """Cancel the turn, wait a short time, and end the process group."""
        self._cancelled = True
        turn = self._turn if self._turn and (self._cut or not self._turn.done()) else None
        if self._peer and turn:  # first: the harness must not start different work after the error results
            self._peer.write(method="session/cancel", params={"sessionId": self.id})
        for link in self._links:
            link.cancel()  # each open tool call gets an error result
        await self._until(lambda: not self._links, EXIT_S)
        if self._peer:
            if turn:
                await self._until(turn.done, CANCEL_S)
            self._peer.writer.close()
        if not await self._until(self._exited, EXIT_S):
            self._signal(signal.SIGTERM)
            await self._until(self._exited, EXIT_S)
        self._signal(signal.SIGKILL)  # also the children that the harness left
        if self._reader:
            self._reader.cancel()
        if self._server:
            self._server.close()
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
        await self._until(self._exited, EXIT_S)
        if self._late:
            raise asyncio.CancelledError

    async def _until(self, done: Callable[[], bool], seconds: float) -> bool:
        """Wait, also after a cancel: asyncio.run cancels all tasks, and the harness must end first. close() raises the cancel later."""
        end = time.monotonic() + seconds
        while not done() and time.monotonic() < end:
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                self._late = True
        return done()

    def _exited(self) -> bool:
        return self._process is None or self._process.returncode is not None

    def _signal(self, number: int) -> None:
        if self._process:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: PermissionError for a group of ended processes
                os.killpg(self._process.pid, number)

    # The ACP side.

    async def _request(self, method: str, params: Mapping[str, Any]) -> "asyncio.Future[Any]":
        assert self._peer
        if self._lost:
            raise self._lost
        self._number += 1
        future = self._waiting[self._number] = asyncio.get_running_loop().create_future()
        future.add_done_callback(lambda done: done.cancelled() or done.exception())
        if method == "session/prompt":  # before the send: a tool call can come during it
            self._turn = future
            future.add_done_callback(lambda _: self.calls.put_nowait(None))
        try:
            await self._peer.send(id=self._number, method=method, params=params)
        except (OSError, TimeoutError):
            await asyncio.wait({future}, timeout=2 * EXIT_S)  # the reader knows why the harness stopped
            raise self._lost or AcpError("the harness does not read its input") from None
        return future

    async def _ask(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        try:
            result = await asyncio.wait_for(await self._request(method, params), self._runner.timeout_s)
        except TimeoutError:
            raise AcpError(f"the harness did not answer {method} in {self._runner.timeout_s:g} s") from None
        return result if isinstance(result, dict) else {}

    async def prompt(self, texts: Sequence[str]) -> None:
        self._text, self._size = [], 0
        await self._request("session/prompt", {"sessionId": self.id, "prompt": [{"type": "text", "text": text} for text in texts]})

    async def _read(self) -> None:
        assert self._peer
        error = AcpError("the harness closed the connection")
        try:
            while (message := await self._peer.receive()) is not None:
                await self._handle(message)
            if self._process:
                error = AcpError(f"the harness stopped with exit code {await asyncio.wait_for(self._process.wait(), EXIT_S)}")
        except asyncio.CancelledError:
            self._cut = True  # the harness still runs
            raise
        except AcpError as found:
            error = found
        except (OSError, TimeoutError):
            pass
        except (AttributeError, KeyError, TypeError, ValueError):
            error = AcpError("the harness sent a message with a wrong structure")
        finally:
            self._lost = error
            for future in self._waiting.values():
                if not future.done():
                    future.set_exception(error)

    async def _handle(self, message: dict[str, Any]) -> None:
        assert self._peer
        method, params = message.get("method"), message.get("params") or {}
        if method is None:
            future = self._waiting.pop(message.get("id"), None)
            if future and not future.done():
                if error := message.get("error"):
                    future.set_exception(ReplyError(f"the harness returned error {str(error.get('code'))[:20]}: {str(error.get('message'))[:300]}"))
                else:
                    future.set_result(message.get("result"))
        elif method == "session/update":
            if self.id and params["sessionId"] == self.id:  # session/load sends the old messages before self.id is set
                self._update(params["update"])
        elif method == "session/request_permission":
            await self._peer.send(id=message["id"], result={"outcome": self._refuse(params["options"])})
        elif "id" in message:
            await self._peer.send(id=message["id"], error={"code": -32601, "message": "this client does not have the method"})

    def _update(self, update: dict[str, Any]) -> None:
        kind = update["sessionUpdate"]
        if kind == "tool_call":  # the output is the text after the last tool call
            self._text, self._size = [], 0
        elif kind == "agent_message_chunk" and update["content"]["type"] == "text":
            text = update["content"]["text"]
            self._size += len(text)
            if self._size > MAX_OUTPUT:
                raise AcpError(f"the harness sent more than {MAX_OUTPUT} characters of output")
            self._text.append(text)

    def _refuse(self, options: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Never permit: this request is for the harness itself. A tool of unop has its gate in invoke."""
        if not self._warned:
            self._warned = True
            print("warning: the harness asked for permission, and unop refused. For the tools of unop, permit the MCP server"
                  " 'unop' in the settings of the harness", file=sys.stderr)
        refusals = {option["kind"]: option["optionId"] for option in options if option["kind"] in ("reject_once", "reject_always")}
        if self._cancelled or not refusals:
            return {"outcome": "cancelled"}
        return {"outcome": "selected", "optionId": refusals.get("reject_once", refusals.get("reject_always"))}

    def usable(self) -> bool:
        return self._lost is None

    def finish(self) -> bool:
        """Read the result of the turn. Return False if the harness must get more text."""
        assert self._turn
        result = self._turn.result()
        reason = result.get("stopReason") if isinstance(result, dict) else None
        if reason != "end_turn":
            raise AcpError(f"the harness stopped without a usable output: {reason if reason in REASONS else 'unknown reason'}")
        if self._tools and not self._connected:
            raise AcpError("the harness did not connect to the MCP server with the tools of unop")
        return not self.untold

    def output(self, output_type: Any) -> Any:
        """Permit text or a code fence around the object, and an object without the key output. The kernel validates the value."""
        text = "".join(self._text)
        if output_type is str:
            return text
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end < start:
            raise ValueError(f"the harness did not return a JSON object. Its answer starts with {json.dumps(text[:80], ensure_ascii=False)}. For plain text, use output_type=str")
        value: dict[str, Any] = json.loads(text[start:end + 1])
        return value.get("output", value)

    # The MCP side.

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task, peer = asyncio.current_task(), _Peer(reader, writer, self._redactor)
        assert task
        self._links.add(task)
        try:
            if not hmac.compare_digest(await asyncio.wait_for(reader.readline(), EXIT_S * 10), f"{self._secret}\n".encode()):
                return
            self._connected = True
            while (message := await peer.receive()) is not None:
                await self._answer(peer, message)
        except (asyncio.CancelledError, AcpError, OSError, TimeoutError, AttributeError, KeyError, TypeError, ValueError):
            pass  # the harness sees that the server closed
        finally:
            self._links.discard(task)
            for id, (owner, number) in list(self._open.items()):
                if owner is peer:
                    del self._open[id]
                    peer.write(id=number, result=_result("unop stopped this call.", error=True))
            writer.close()

    async def _answer(self, peer: _Peer, message: dict[str, Any]) -> None:
        method, params = message.get("method"), message.get("params") or {}
        if method == "notifications/cancelled":
            for id, entry in list(self._open.items()):
                if entry == (peer, params["requestId"]):
                    del self._open[id]
        if "id" not in message or method is None:
            return
        reply: dict[str, Any]
        if method == "initialize":
            version = params.get("protocolVersion")
            reply = {"result": {"protocolVersion": version if version in MCP_VERSIONS else MCP_VERSIONS[0],
                                "capabilities": {"tools": {}}, "serverInfo": {"name": "unop", "version": VERSION}}}
        elif method == "ping":
            reply = {"result": {}}
        elif method == "tools/list":
            reply = {"result": {"tools": [{"name": tool.name, "description": str(tool.schema.get("description", "")),
                                           "inputSchema": {"type": "object"} | dict(tool.schema)} for tool in self._tools.values()]}}
        elif method != "tools/call":
            reply = {"error": {"code": -32601, "message": "this server does not have the method"}}
        elif params["name"] not in self._tools or not isinstance(params.get("arguments") or {}, dict):
            reply = {"error": {"code": -32602, "message": "unknown tool or wrong arguments"}}
        elif self._made >= MAX_CALLS or self._turn is None or self._turn.done():
            reply = {"result": _result("unop does not accept more calls now.", error=True)}
        else:
            self._made += 1
            call = ToolCall(secrets.token_hex(8), params["name"], params.get("arguments") or {})
            self._open[call.id] = peer, message["id"]
            self.calls.put_nowait(call)
            return
        await peer.send(id=message["id"], **reply)

    def waits(self, id: str) -> bool:
        return id in self._open and self._turn is not None and not self._turn.done()

    async def answer(self, id: str, value: Json, steers: Sequence[str] = ()) -> bool:
        """Send the result of a tool call. Return False if the harness does not wait for it."""
        waits = self.waits(id)
        peer, number = self._open.pop(id, (None, None))
        if not waits or not peer:
            return False
        try:
            await peer.send(id=number, result=_result(json.dumps(value, ensure_ascii=False), *steers))
        except (OSError, TimeoutError):
            return False
        return True


def _result(*texts: str, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text} for text in texts], "isError": error}


def _form(req: AgentRequest) -> list[str]:
    """The text that asks for a typed output."""
    if req.output_type is str:
        return []
    value = TypeAdapter(req.output_type).json_schema()
    shared = {"$defs": value.pop("$defs")} if "$defs" in value else {}  # a $ref starts at the root
    schema = {"type": "object", "properties": {"output": value}, "required": ["output"]} | shared
    return ["When all work is done, return the final answer as one JSON object and no other text. The object must match this JSON"
            f" schema: {json.dumps(schema)}"]


def _report(done: Sequence[Mapping[str, Any]]) -> str:
    return ("The work stopped for a decision and continues now. The tool calls in this list are complete. Do not make them again. "
            f"Use their results, and continue the task: {json.dumps(done, ensure_ascii=False)}")
