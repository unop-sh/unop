"""A run without effects. No request, tool, model, hook command, or plugin of the run starts. Fixtures give the answers.

guard() also refuses sockets, processes, and file changes of the workflow code itself. It finds a mistake. It is not a
sandbox: native code and ctypes can avoid it.
"""

import contextlib
import fnmatch
import json
import os
import socket
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from .contracts import AgentRunner, Json, Request, Response, RunnerCapabilities, RunnerSpec, ToolCall
from .defaults.mock_runner import MockAgentRunner

KEYS = {"status", "body", "undo_data", "output", "calls"}
SOCKETS = ("socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr")
PROCESSES = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "pty.spawn", "os.kill", "os.killpg")
CHANGES = ("os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.truncate", "os.chmod", "os.chown", "os.utime")


class DryRunRefused(Exception):
    """The workflow code tried to have an effect that unop cannot simulate."""


_folder: str | None = None  # the only directory that can change. None: no dry run is active
_installed = False


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if _folder is None:
        return
    if sys.platform == "win32" and event in SOCKETS and sys._getframe(1).f_code.co_filename == socket.__file__ and "socketpair" in sys._getframe(1).f_code.co_name:
        return  # the event loop of Windows connects to itself
    if event in SOCKETS or event in PROCESSES:
        raise DryRunRefused(f"dry run: the workflow code tried {event}. Use ctx.request, or do this part in a live run")
    paths: list[Any] = []
    if event == "open":
        path, mode, flags = args
        if (isinstance(mode, str) and set(mode) & set("wax+")) or (flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            paths = [path]
    elif event in CHANGES:
        paths = [args[0], args[1]] if event in ("os.rename", "os.link", "os.symlink") else [args[0]]
    for path in paths:
        if isinstance(path, int):  # a file that is already open
            continue
        full = os.path.realpath(os.fsdecode(path))
        if full != os.devnull and not Path(full).is_relative_to(_folder):
            raise DryRunRefused(f"dry run: the workflow code tried to change {full}. Use ctx.output_path for a result file")


@contextlib.contextmanager
def guard(folder: Path) -> Iterator[None]:
    """Refuse the effects of the workflow code while the run executes."""
    global _folder, _installed
    if not _installed:
        sys.addaudithook(_audit)  # Python cannot remove a hook
        _installed = True
    before = sys.dont_write_bytecode, tempfile.tempdir
    _folder = os.path.realpath(folder)
    sys.dont_write_bytecode, tempfile.tempdir = True, _folder
    try:
        yield
    finally:
        _folder = None
        sys.dont_write_bytecode, tempfile.tempdir = before


def example(schema: Any, root: Any = None) -> Any:
    """The smallest value for the usual parts of a JSON Schema."""
    root = root or schema
    if "$ref" in schema:
        return example(root["$defs"][schema["$ref"].rsplit("/", 1)[1]], root)
    for key in ("default", "const"):
        if key in schema:
            return schema[key]
    if "enum" in schema:
        return schema["enum"][0]
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            return example(schema[key][0], root)
    match schema.get("type"):
        case "object":
            return {name: example(part, root) for name, part in schema.get("properties", {}).items() if name in schema.get("required", ())}
        case "array":
            return [example(schema.get("items", {}), root)] * schema.get("minItems", 0)
        case "string":
            return "example".ljust(schema.get("minLength", 0), "x")[:schema.get("maxLength")]
        case "integer" | "number":
            return schema.get("minimum", schema["exclusiveMinimum"] + 1 if "exclusiveMinimum" in schema else 0)
        case "boolean":
            return False
    return None


class DryRun:
    """The answers of one dry run. A fixture is an object, or a list with one object for each call. The last one repeats.

    Keys: "METHOD target", "tool name", or "agent step". They can contain *. The first match wins.
    """

    def __init__(self, folder: Path, fixtures: Any = None) -> None:
        self.folder = folder
        self.fixtures: dict[str, list[dict[str, Any]]] = {}
        fixtures = {} if fixtures is None else fixtures
        if not isinstance(fixtures, dict):
            raise ValueError("fixtures must be a JSON object")
        for key, value in fixtures.items():
            answers = value if isinstance(value, list) else [value]
            if not answers or any(not isinstance(item, dict) or set(item) - KEYS for item in answers):
                raise ValueError(f"fixture {key!r} needs an object with {', '.join(sorted(KEYS))}")
            self.fixtures[key] = answers
        self.used: dict[str, int] = {}
        self.empty: list[str] = []  # the calls without a fixture

    def find(self, subject: str) -> dict[str, Any] | None:
        for key, answers in self.fixtures.items():
            if fnmatch.fnmatchcase(subject, key):
                count = self.used.get(key, 0)
                self.used[key] = count + 1
                return answers[min(count, len(answers) - 1)]
        return None

    def unused(self) -> list[str]:
        return [key for key in self.fixtures if key not in self.used]

    def answer(self, request: Request) -> tuple[Response, tuple[Json] | None, str]:
        """The response, the undo data of a tool, and the text for the trace."""
        tool = request.connection == "tool"
        subject = f"tool {request.target}" if tool else f"{request.op} {request.target}"
        found = self.find(subject)
        if found is None and subject not in self.empty:
            self.empty.append(subject)
        fixture = found or {}
        status = fixture.get("status", None if tool else 200)
        effect: Any = "applied" if status is None or status < 400 else "none" if status < 500 else "unknown"
        undo = (fixture["undo_data"],) if "undo_data" in fixture else None
        return Response("", effect, status, fixture.get("body", None if tool else {})), undo, "fixture" if found else "no fixture: empty answer"

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("dry-run", "1", model or "default", {}, RunnerCapabilities("strict", True, "native"))

    def runner(self, step: str, output_type: Any) -> AgentRunner:
        """A model that gives the fixture of the step, or an example of the output type."""
        fixture = self.find(f"agent {step}") or {}
        calls = [ToolCall(str(number), call["tool"], call.get("args", {})) for number, call in enumerate(fixture.get("calls", ()))]
        output = fixture["output"] if "output" in fixture else example(TypeAdapter(output_type).json_schema())
        return MockAgentRunner(calls=calls, output=output)


def load(path: str | None) -> Mapping[str, Any] | None:
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else None
