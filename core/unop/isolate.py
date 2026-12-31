"""The kernel side of an isolated run: V01_CONTRACT.md section 3.16.

The workflow code runs in a different process, which an executor plugin starts. The engine, journal, policy, secrets, plugins,
and model stay here. Each message of that process is untrusted: it can only ask for what a step context gives.
"""

import asyncio
import contextlib
import copy
import json
import os
import re
import secrets
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import InvalidStateError
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError, WithJsonSchema

from . import plugins, policy, system
from .contracts import Box, Executor, Handler, Json, Risk, ToolCall
from .defaults.mock_runner import MockAgentRunner
from .execution import CHANGING_TOOL, StepRun, ToolCallContext, dump
from .manifest import Manifest, ManifestError
from .runtime import Engine, RunError, StepSpec, Tool, Workflow
from .worker import Peer

LOAD_S = 120
STOP_S = 5
MAX_CALLS = 1000  # open calls of the workflow code
MAX_PRINT = 1024 * 1024
AGENT_OPTIONS = {"tools", "context", "model", "agent", "skills", "command", "arguments"}
STEP_CALLS = ("request", "approve", "agent", "record_undo", "file", "now", "output")


class Gone(BaseException):
    """The isolated process ended. The run stays resumable, as after a crash. BaseException: no step can handle it."""


def safe(text: Any, size: int = 20_000) -> str:
    """Escape the terminal control characters of untrusted text."""
    return re.sub(r"[^\n\t -~\xa0-\U0010ffff]|[\u202a-\u202e\u2066-\u2069]", lambda found: found[0].encode("unicode_escape").decode(), str(text)[:size])


def conform(value: Any, schema: Any, root: Any = None) -> Any:
    """Check a value against the usual parts of a JSON Schema, and fill the defaults. The isolated code does the complete check."""
    root = root or schema
    if "$ref" in schema:
        return conform(value, root["$defs"][schema["$ref"].rsplit("/", 1)[1]], root)
    if options := schema.get("anyOf") or schema.get("oneOf"):
        for option in options:
            with contextlib.suppress(ValueError):
                return conform(value, option, root)
        raise ValueError(f"{json.dumps(value)[:200]} matches no permitted type")
    if "enum" in schema and value not in schema["enum"] or "const" in schema and value != schema["const"]:
        raise ValueError(f"{json.dumps(value)[:200]} is not a permitted value")
    kinds: Mapping[str, Any] = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "null": type(None), "array": list, "object": dict}
    kind = schema.get("type")
    if kind in kinds and (not isinstance(value, kinds[kind]) or isinstance(value, bool) and kind in ("integer", "number")):
        raise ValueError(f"{json.dumps(value)[:200]} is not of type {kind}")
    if isinstance(value, list):
        return [conform(item, schema.get("items", {}), root) for item in value]
    if isinstance(value, dict):
        known, extra = schema.get("properties", {}), schema.get("additionalProperties", True)
        if missing := [name for name in schema.get("required", ()) if name not in value]:
            raise ValueError(f"{missing[0]} is absent")
        if extra is False and (more := [name for name in value if name not in known]):
            raise ValueError(f"{more[0]} is not permitted")
        found = {name: conform(item, known.get(name, extra if isinstance(extra, dict) else {}), root) for name, item in value.items()}
        return {**{name: part["default"] for name, part in known.items() if "default" in part and name not in found}, **found}
    return value


def _output_type(schema: Mapping[str, Any]) -> Any:
    """The type that a runner gets for the JSON Schema of the isolated code."""
    if schema == {"type": "string"}:
        return str
    return Annotated[Any, WithJsonSchema(dict(schema)), AfterValidator(lambda value: conform(value, schema))]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Step(_Strict):
    id: str
    key: str | None
    scope: Literal["run", "workflow"]
    connections: list[str] | None
    retries: int
    backoff_s: float


class _Tool(_Strict):
    schema_: dict[str, Any]
    risk: Risk
    undo: str | None
    irreversible: bool


class _Runner(_Strict):
    calls: list[dict[str, Any]]
    output: Any


class _Description(_Strict):
    steps: list[_Step]
    tools: dict[str, _Tool]
    undos: list[str]
    main: bool
    runner: _Runner | str | None


class _Arguments:
    def __init__(self, schema: Mapping[str, Any]) -> None:
        self.schema = schema

    def model_json_schema(self) -> Mapping[str, Any]:
        return self.schema


class RemoteWorkflow(Workflow):
    """The steps, tools, and undo handlers of the isolated code. Each handler is a message."""

    def __init__(self, isolation: "Isolation", manifest: Manifest, flow: str, found: _Description) -> None:
        super().__init__(manifest.name)
        self.isolation, self.flow = isolation, flow
        for step in found.steps:
            self._add(self.steps, step.id, StepSpec(step.id, self.step_handler(step.id), step.key, step.scope, step.connections, step.retries, step.backoff_s))
        for name, tool in found.tools.items():
            if tool.risk == "mutate" and tool.undo is None and not tool.irreversible:
                raise ManifestError(f"tool {name}: set undo or irreversible=True")
            self._add(self.tools, name, Tool(self._tool_handler(name), tool.risk, tool.undo, tool.irreversible, _Arguments(tool.schema_)))
        for name in found.undos:
            self._add(self.undos, name, self._undo_handler(name))
        self.entry = self._main if found.main else None
        if isinstance(found.runner, _Runner):
            self.runner = MockAgentRunner(calls=[ToolCall(**call) for call in found.runner.calls], output=found.runner.output)
        elif found.runner:
            raise RunError(f"an isolated workflow cannot contain the runner {safe(found.runner, 80)}. Set the manifest key runner instead")

    def step_handler(self, name: str, token: int = 0) -> Handler:
        async def handler(ctx: Any, *_: Any) -> Any:
            return await self.isolation.invoke("step", self.flow, ctx.engine, ctx, name=name, token=token)

        return handler

    def _undo_handler(self, name: str) -> Handler:
        async def handler(ctx: Any, data: Any) -> Any:
            return await self.isolation.invoke("undo", self.flow, ctx.engine, ctx, name=name, data=data)

        return handler

    def _tool_handler(self, name: str) -> Handler:
        async def handler(context: ToolCallContext, /, **args: Any) -> Any:
            value, undo = await self.isolation.invoke("tool", self.flow, None, None, name=name, args=args, call_id=context.call_id)
            if undo:
                context.record_undo(undo[0])
            return value

        return handler

    async def _main(self, _: Any) -> Any:
        return await self.isolation.invoke("main", self.flow, self.engine.get(), None)

    def tool_args(self, name: str, args: Mapping[str, Json]) -> dict[str, Any]:
        arguments = self.tools[name].arguments
        return dict(conform(dict(args), arguments.schema)) if isinstance(arguments, _Arguments) else super().tool_args(name, args)

    def load(self, manifest: Manifest, flow: str) -> Workflow:
        return self.isolation.load(manifest, flow)


class _Scope:
    """One handler that runs in the isolation, and the calls that it makes."""

    def __init__(self, engine: Engine | None, ctx: StepRun | None) -> None:
        self.engine, self.ctx = engine, ctx
        self.errors: dict[int, Exception] = {}
        self.tasks: dict[asyncio.Task[None], str] = {}
        self.halted: asyncio.Future[BaseException] = asyncio.get_running_loop().create_future()


class Isolation:
    """One process for one command. Use it as a context manager."""

    def __init__(self, name: str, layers: Sequence[policy.Layer], manifest: Manifest, base: Path, run_id: str, say: Callable[[str], None]) -> None:
        self.name, self.say = name, say
        self.driver: Executor = plugins.start("executor", name, layers)
        self.outputs = outputs(manifest, base, run_id)
        self.made = not self.outputs.exists()
        self.outputs.mkdir(parents=True, exist_ok=True)
        package = Path(__file__).parent
        directory = manifest.workflow_path.parent
        # A workflow with a config.toml has its own directory. A single file does not show its neighbors.
        whole = manifest.workflow_path.with_name("config.toml").exists()
        self.box = Box(f"unop-{secrets.token_hex(6)}", ("-m", "unop.worker"), [directory] if whole else [manifest.workflow_path],
                       hidden(directory, manifest) if whole else [], self.outputs, package)
        self.scopes: dict[int, _Scope] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ended = threading.Event()

    def __enter__(self) -> Self:
        try:
            self.process = subprocess.Popen(self.driver.start(self.box), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            **system.GROUP)  # Ctrl-C is for the kernel, which then stops the box
        except Exception as error:
            self._tidy()
            raise RunError(f"executor {self.name}: {error}") from error
        assert self.process.stdin and self.process.stdout
        self._printer = threading.Thread(target=self._prints, daemon=True)
        self._printer.start()
        self.peer = Peer(self.process.stdout, self.process.stdin, self._later, self._end)
        return self

    def __exit__(self, *_: object) -> None:
        self.peer.close()  # the worker ends when its stdin ends
        try:
            self.process.wait(1)
        except subprocess.TimeoutExpired:
            if command := self.driver.stop(self.box):
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(command, capture_output=True, timeout=30)
            try:
                self.process.wait(STOP_S)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self._printer.join(1)
        self._tidy()

    def _tidy(self) -> None:
        if self.made:
            with contextlib.suppress(OSError):  # not empty: the run made files
                self.outputs.rmdir()

    def _prints(self) -> None:
        assert self.process.stderr
        left = MAX_PRINT
        while line := self.process.stderr.readline(8192):
            if left > 0:
                self.say(f"[{self.name}] {safe(line.decode(errors='replace').rstrip())}")
            left -= len(line)

    def _later(self, message: dict[str, Any]) -> None:
        if self.loop is None:
            raise ValueError("a call without a handler")
        with contextlib.suppress(RuntimeError):  # the loop is closed
            self.loop.call_soon_threadsafe(self._serve, message)

    def _end(self) -> None:
        self.ended.set()
        for future in list(self.peer._waiting.values()):
            with contextlib.suppress(InvalidStateError):
                future.set_exception(self._gone())

    def _gone(self) -> Gone:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(1)
        return Gone(f"the isolated process of executor {self.name} stopped (exit code {self.process.poll()}). 'unop resume' continues a run that started")

    # Calls to the isolated code.

    def load(self, manifest: Manifest, flow: str = "") -> Workflow:
        _, future = self.peer.call("load", flow=flow, path=str(manifest.workflow_path), digest=manifest.code_digest)
        if self.ended.is_set() and not future.done():
            raise self._gone()
        try:
            answer = future.result(LOAD_S)
        except TimeoutError:
            raise ManifestError(f"{manifest.workflow_path}: the file did not load in {LOAD_S} s") from None
        if error := answer.get("error"):
            raise ManifestError(safe(error.get("message")))
        try:
            value = answer["value"]
            for tool in value["tools"].values():
                tool["schema_"] = tool.pop("schema")
            return RemoteWorkflow(self, manifest, flow, _Description.model_validate(value))
        except (AttributeError, KeyError, TypeError, ValidationError, ValueError) as error:
            raise ManifestError(f"{manifest.workflow_path}: {safe(error)}") from error

    async def invoke(self, op: str, flow: str, engine: Engine | None, ctx: StepRun | None, **data: Any) -> Any:
        """Run one handler. A stop of the kernel does not wait for the isolated code."""
        self.loop = asyncio.get_running_loop()
        scope = _Scope(engine, ctx)
        if engine:
            data |= {"run_id": engine.run_id, "vars": dump(engine.vars), "config": dump(copy.deepcopy(engine.config)), "outputs": str(self.outputs)}
        number, future = self.peer.call(op, flow=flow, **data)
        self.scopes[number] = scope
        if self.ended.is_set() and not future.done():
            raise self._gone()
        waiting = asyncio.wrap_future(future)
        try:
            await asyncio.wait({waiting, scope.halted}, return_when=asyncio.FIRST_COMPLETED)
            if scope.halted.done():
                raise scope.halted.result()
            answer = waiting.result()
        except asyncio.CancelledError:
            tasks = list(scope.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if scope.halted.done():  # a step made a different end of the cancellation, such as a suspension
                raise scope.halted.result() from None
            raise
        finally:
            del self.scopes[number]
            if not waiting.done():
                self.peer.send(op="cancel", on=number)
                waiting.cancel()
            for task, kind in scope.tasks.items():
                if kind not in ("step", "subflow"):  # the engine closes the open steps
                    task.cancel()
        if (error := answer.get("error")) is None:
            return answer.get("value")
        error = error if isinstance(error, dict) else {}
        if known := scope.errors.get(error["ref"] if isinstance(error.get("ref"), int) else 0):
            raise known
        kind = str(error.get("type"))
        raised = type(kind if kind.isidentifier() else "Error", (Exception,), {})(safe(error.get("message")))
        raised.add_note(safe(error.get("trace", "")))
        raise raised

    # Calls from the isolated code.

    def _serve(self, message: dict[str, Any]) -> None:
        on, number, op = message.get("on"), message.get("id"), message.get("op")
        scope = self.scopes.get(on) if isinstance(on, int) else None
        if scope is None or sum(len(item.tasks) for item in self.scopes.values()) >= MAX_CALLS:
            self.peer.send(to=number, error={"type": "Refused", "message": "this handler has ended, or it has too many open calls", "ref": 0})
            return
        task = asyncio.create_task(self._answer(scope, number, str(op), message))
        scope.tasks[task] = str(op)
        task.add_done_callback(lambda done: scope.tasks.pop(done, None))

    async def _answer(self, scope: _Scope, number: Any, op: str, message: dict[str, Any]) -> None:
        try:
            self.peer.send(to=number, value=dump(await self._perform(scope, op, message)))
        except asyncio.CancelledError:
            self.peer.send(to=number, error={"halt": True})
        except Exception as error:
            reference = len(scope.errors) + 1
            scope.errors[reference] = error
            self.peer.send(to=number, error={"ref": reference, "type": type(error).__name__, "message": str(error)})
        except BaseException as error:  # a suspension or a stop: the isolated code cannot catch it
            if not scope.halted.done():
                scope.halted.set_result(error)
            self.peer.send(to=number, error={"halt": True})

    async def _perform(self, scope: _Scope, op: str, message: dict[str, Any]) -> Any:
        engine, ctx = scope.engine, scope.ctx
        if op == "step" and engine:
            workflow = engine.workflow
            assert isinstance(workflow, RemoteWorkflow)
            spec = workflow.steps[message["name"]]
            return await engine.step(spec._replace(handler=workflow.step_handler(spec.id, int(message["token"]))), list(message["args"]))
        if op == "subflow" and engine and ctx is None:
            return await engine.subflow(str(message["name"]), **dict(message["variables"]))
        if ctx is None or op not in STEP_CALLS:
            raise ValueError(f"{safe(op, 80)} is not available here")
        match op:
            case "request":
                undo = message["undo"]
                CHANGING_TOOL.set(message.get("in_tool") is True)  # each message has its own task
                return await ctx.request(str(message["connection"]), str(message["method"]), str(message["path"]), undo=undo if undo is None else str(undo),
                                         irreversible=message["irreversible"] is True, **dict(message["args"]))
            case "approve":
                driver = message["driver"]
                return await ctx.approve(str(message["reason"]), driver=driver if driver is None else str(driver))
            case "agent":
                options = dict(message["options"])
                if wrong := options.keys() - AGENT_OPTIONS:
                    raise TypeError(f"ctx.agent.run has no argument {safe(sorted(wrong)[0], 80)}")
                return await ctx.agent.run(str(message["prompt"]), output_type=_output_type(message["schema"]), **options)
            case "record_undo":
                return ctx.record_undo(str(message["call_id"]), message["data"])
            case "file":
                name = str(message["path"])
                if not (ctx.engine.root / name).resolve().is_relative_to(ctx.engine.root):
                    raise ValueError(f"{safe(name, 200)} is outside the workflow directory")
                ctx.files.append(name)
                return ctx.record(f"file:{ctx.engine.where}{name}", str(message["digest"])[:64])
            case "output":
                return ctx.output(str(message["step"]))
        return ctx.now()


def outputs(manifest: Manifest, base: Path, run_id: str) -> Path:
    """The only place that the isolated code can write. The author writes its name, thus it must stay below the base."""
    base = base.resolve()
    path = (base / str(manifest.data.get("outputs") or "outputs/{run_id}").replace("{run_id}", run_id)).resolve()
    parts = path.relative_to(base).parts if path.is_relative_to(base) else ()
    if not parts or any(part.startswith(".") for part in parts) or path.is_file():
        raise RunError(f"an isolated run needs an outputs directory below {base}")
    if path == manifest.workflow_path.parent or manifest.workflow_path.is_relative_to(path):
        raise RunError("the outputs directory must not contain the workflow")
    return path


def hidden(directory: Path, manifest: Manifest) -> list[Path]:
    """Names with a dot, such as .env, .git, and .runtime, and the files of file:// secrets."""
    found = []
    for folder, folders, files in os.walk(directory):
        found += [Path(folder, name) for name in [*folders, *files] if name.startswith(".")]
        folders[:] = [name for name in folders if not name.startswith(".")]
    for item in manifest.tree():
        for table in dict(item.data.get("connections") or {}).values():  # type: ignore[arg-type]
            reference = str(table.get("secret_ref") or "")  # type: ignore[union-attr]
            path = Path(reference.removeprefix("file://"))
            if reference.startswith("file://") and path.resolve().is_relative_to(directory) and path.is_file():
                found.append(path.resolve())
    return found


def refuse_host_code(manifest: Manifest, operator: Sequence[policy.Layer]) -> None:
    """The author must not start a program on this computer in a different way."""
    ruled = {name for layer in operator for name in layer.data.get("plugins") or ()}  # type: ignore[union-attr]
    for item in manifest.tree():
        for _, hook in item.hooks:
            if hook.prompt is None:
                raise RunError(f"{hook.source}: a {hook.on} hook runs a program outside the isolation. An isolated run permits prompt hooks only")
        if tables := [name for name in item.data.get("plugins") or () if name not in ruled]:  # type: ignore[union-attr]
            raise RunError(f"[plugins.{tables[0]}] configures code outside the isolation. An operator must write this table in "
                           f"{policy.operator_policy_paths()[0]}")


def choose(operator: Sequence[policy.Layer], asked: bool, recorded: str | None) -> str | None:
    """The executor of this command. The operator file wins. A run keeps its executor."""
    names = {str(layer.data["executor"]) for layer in operator if layer.data.get("executor")}
    if len(names) > 1:
        raise RunError(f"the operator files name different executors: {', '.join(sorted(names))}")
    if names or recorded:
        return next(iter(names), recorded)
    if not asked:
        return None
    installed = sorted(name.partition(":")[2] for name in plugins.discover() if name.startswith("executor:"))
    if len(installed) != 1:
        raise RunError("no installed plugin provides an executor. unop-container is one" if not installed else
                       f"set executor in {policy.operator_policy_paths()[0]} to one of: {', '.join(installed)}")
    return installed[0]
