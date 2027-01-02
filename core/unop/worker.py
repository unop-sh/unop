"""The process inside the isolation. It executes the workflow file and asks the kernel for each effect.

It has no journal, policy, or secret. Each line on stdin and stdout is one JSON message:
{"id": 1, "op": "step", ...} is a call, and {"to": 1, "value": ...} or {"to": 1, "error": ...} is its answer.
"""

import asyncio
import contextlib
import hashlib
import itertools
import json
import os
import queue
import sys
import threading
import traceback
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, InvalidStateError
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

from pydantic import TypeAdapter

from . import system
from .contracts import Json, Response
from .defaults.mock_runner import MockAgentRunner
from .execution import CHANGING_TOOL, CallFailed, CallUnknown, Refused, ToolCallContext, dump
from .runtime import StepFailed, StepSpec, Workflow, _return_type, load_workflow

MAX_LINE = 16 * 1024 * 1024
ERRORS: Mapping[str, type[Exception]] = {kind.__name__: kind for kind in (CallFailed, CallUnknown, Refused, StepFailed)}


class Halt(BaseException):
    """The kernel stopped this handler. BaseException: user code must not catch it by accident."""


class Peer:
    """Both sides of the connection use this class. Threads read and write, thus a blocked side does not block the other."""

    def __init__(self, reader: IO[bytes], writer: IO[bytes], serve: Callable[[dict[str, Any]], None], end: Callable[[], None]) -> None:
        self._reader, self._writer, self._serve, self._end = reader, writer, serve, end
        self._ids = itertools.count(1)
        self._waiting: dict[int, Future[Any]] = {}
        self._queue: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        for target in (self._read, self._write):
            threading.Thread(target=target, daemon=True).start()

    def send(self, **message: Any) -> None:
        self._queue.put(json.dumps(message).encode() + b"\n")

    def call(self, op: str, **data: Any) -> tuple[int, Future[Any]]:
        number, future = next(self._ids), Future[Any]()
        self._waiting[number] = future
        self.send(id=number, op=op, **data)
        return number, future

    def close(self) -> None:
        self._queue.put(None)

    def _write(self) -> None:
        try:
            while (line := self._queue.get()) is not None:
                self._writer.write(line)
                self._writer.flush()
            self._writer.close()
        except (OSError, ValueError):  # the other side is gone. The reader sees it too
            pass

    def _read(self) -> None:
        try:
            while (line := self._reader.readline(MAX_LINE)).endswith(b"\n"):
                message = json.loads(line)
                if "to" not in message:
                    self._serve(message)
                elif future := self._waiting.pop(message["to"], None):
                    with contextlib.suppress(InvalidStateError):  # nobody waits for it now
                        future.set_result(message)
        except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):  # not a valid message
            pass
        self._end()


class Worker:
    def __init__(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        self.loop = asyncio.get_running_loop()
        self.flows: dict[str, Workflow] = {}
        self.roots: dict[str, Path] = {}
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.held: dict[int, Sequence[Any]] = {}  # arguments of a step call, which can be Python objects
        self.tokens = itertools.count(1)
        self.peer = Peer(reader, writer, lambda message: self._later(message), lambda: os._exit(0))

    def _later(self, message: dict[str, Any]) -> None:
        self.loop.call_soon_threadsafe(self._begin, message)

    def _begin(self, message: dict[str, Any]) -> None:
        if message["op"] == "cancel":
            if task := self.tasks.get(message["on"]):
                task.cancel()
            return
        self.tasks[message["id"]] = self.loop.create_task(self._run(message))

    async def _run(self, message: dict[str, Any]) -> None:
        number = message["id"]
        try:
            self.peer.send(to=number, value=await getattr(self, f"op_{message['op']}")(message))
        except (Halt, asyncio.CancelledError):
            self.peer.send(to=number, error={"type": "Cancelled", "message": ""})
        except BaseException as error:  # also SystemExit: the kernel decides what it means
            reference = getattr(error, "unop_ref", None)
            self.peer.send(to=number, error={
                "ref": reference, "type": type(error).__name__, "message": str(error), "trace": "".join(traceback.format_exception(error))[-8000:]})
        finally:
            del self.tasks[number]

    # Calls to the kernel.

    def open(self, message: dict[str, Any]) -> Any:
        if error := message.get("error"):
            if error.get("halt"):
                raise Halt
            raised = ERRORS.get(error["type"], type(error["type"], (Exception,), {}))(error["message"])
            raised.unop_ref = error["ref"]  # type: ignore[attr-defined]
            raise raised
        return message["value"]

    async def ask(self, on: int, op: str, **data: Any) -> Any:
        return self.open(await asyncio.wrap_future(self.peer.call(op, on=on, **data)[1]))

    def ask_now(self, on: int, op: str, **data: Any) -> Any:
        return self.open(self.peer.call(op, on=on, **data)[1].result())

    # Calls from the kernel.

    async def op_load(self, message: dict[str, Any]) -> Json:
        path, flow = Path(message["path"]), message["flow"]
        workflow = load_workflow(SimpleNamespace(workflow_path=path, code_digest=message["digest"]), flow)  # type: ignore[arg-type]
        self.flows[flow], self.roots[flow] = workflow, path.parent
        runner = workflow.runner
        return dump({
            "steps": [{key: value for key, value in spec._asdict().items() if key != "handler"} for spec in workflow.steps.values()],
            "tools": {name: {"schema": tool.arguments.model_json_schema(), "risk": tool.risk, "undo": tool.undo,
                             "irreversible": tool.irreversible} for name, tool in workflow.tools.items()},
            "undos": list(workflow.undos), "main": workflow.entry is not None,
            "runner": None if runner is None else {"calls": [call._asdict() for call in runner._calls], "output": runner._output}
            if type(runner) is MockAgentRunner else type(runner).__name__})

    def _enter(self, message: dict[str, Any]) -> Workflow:
        workflow = self.flows[message["flow"]]
        workflow.engine.set(Caller(self, message["id"]))  # type: ignore[arg-type]  # this task has its own context
        return workflow

    async def op_main(self, message: dict[str, Any]) -> Json:
        workflow, on = self._enter(message), message["id"]
        assert workflow.entry

        def subflow(name: str, /, **variables: Json) -> Any:
            answer = asyncio.wrap_future(self.peer.call("subflow", on=on, name=name, variables=dump(variables))[1])

            async def wait() -> Any:
                return self.open(await answer)

            return wait()

        return dump(await workflow.entry(SimpleNamespace(run_id=message["run_id"], vars=message["vars"], config=message["config"], subflow=subflow)))

    async def op_step(self, message: dict[str, Any]) -> Json:
        handler = self._enter(message).steps[message["name"]].handler
        result = await handler(Context(self, message), *self.held.get(message["token"], ()))
        return _return_type(handler).dump_python(result, mode="json")  # type: ignore[no-any-return]

    async def op_undo(self, message: dict[str, Any]) -> Json:
        await self._enter(message).undos[message["name"]](Context(self, message), message["data"])
        return None

    async def op_tool(self, message: dict[str, Any]) -> Json:
        workflow, context = self._enter(message), ToolCallContext(message["call_id"])
        CHANGING_TOOL.set(workflow.tools[message["name"]].risk == "mutate")  # each message has its own task, thus its own value
        result = await workflow.tools[message["name"]].handler(context, **workflow.tool_args(message["name"], message["args"]))
        return [dump(result), None if context.undo_data is None else [dump(context.undo_data[0])]]


class Caller:
    """The engine that a step call of the author finds."""

    def __init__(self, worker: Worker, on: int) -> None:
        self.worker, self.on = worker, on

    async def step(self, spec: StepSpec, args: Sequence[Any]) -> Any:
        token = next(self.worker.tokens)
        self.worker.held[token] = args
        try:
            output = await self.worker.ask(self.on, "step", name=spec.id, args=dump(args), token=token)
        finally:
            del self.worker.held[token]
        return _return_type(spec.handler).validate_python(output)


class Context:
    """StepContext inside the isolation."""

    def __init__(self, worker: Worker, message: dict[str, Any]) -> None:
        self._worker, self._on, self._root = worker, message["id"], worker.roots[message["flow"]]
        self._outputs = Path(message["outputs"])
        self.run_id: str = message["run_id"]
        self.vars: Mapping[str, Json] = message["vars"]
        self.config: Mapping[str, Json] = message["config"]
        self.agent = SimpleNamespace(run=self._agent)

    async def request(self, connection: str, op: str, path: str, *, undo: str | None = None, irreversible: bool = False, **args: Json) -> Response:
        return Response(*await self._worker.ask(self._on, "request", connection=connection, method=op, path=path, undo=undo,
                                                irreversible=irreversible, in_tool=CHANGING_TOOL.get(), args=dump(args)))

    async def approve(self, reason: str, *, driver: str | None = None) -> bool:
        return await self._worker.ask(self._on, "approve", reason=reason, driver=driver) is True

    async def _agent(self, prompt: str = "", *, output_type: Any = str, **options: Any) -> Any:
        adapter = TypeAdapter[Any](output_type)
        return adapter.validate_python(await self._worker.ask(self._on, "agent", prompt=prompt, schema=adapter.json_schema(), options=dump(options)))

    def record_undo(self, call_id: str, data: Json) -> None:
        self._worker.ask_now(self._on, "record_undo", call_id=call_id, data=dump(data))

    def read(self, path: str) -> bytes:
        data = system.inside(self._root, path).read_bytes()
        self._worker.ask_now(self._on, "file", path=str(path), digest=hashlib.sha256(data).hexdigest())
        return data

    def now(self) -> float:
        return float(self._worker.ask_now(self._on, "now"))

    def output(self, step: str) -> Json:
        value: Json = self._worker.ask_now(self._on, "output", step=step)
        return value

    def output_path(self, name: str) -> Path:
        path = (self._outputs / name).resolve()
        if not path.is_relative_to(self._outputs):
            raise ValueError(f"{name} is outside the output directory")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path


async def main() -> None:
    reader, writer = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)  # a print of the workflow must not be a message
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    Worker(reader, writer)
    await asyncio.Event().wait()


if __name__ == "__main__":
    sys.modules["unop.worker"] = sys.modules["__main__"]
    asyncio.run(main())
