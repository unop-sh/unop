"""The common form of a workflow between all formats. Each importer makes it, emit.py writes it as Python, and export.py reads and writes it.

A value is JSON that can also have a Ref (data of an earlier step), a Text (a text with such data in it), or an Unknown (an expression that nobody converted).
"""

import re
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .scrub import Scrubber

EVENT, VARS, NOW = "@event", "@vars", "@now"
RESERVED = {"end", "event", "start", "ctx", "wf", "value", "has", "either", "reached", "skipped", "text", "data", "reply", "undo", "unop", "not_converted", "case", "answer", "granted",
            "contextlib", "datetime", "json", "re", "quote", "any", "str", "float", "bool", "int", "list", "dict", "tuple", "isinstance", "reversed", "map", "print"}


@dataclass(frozen=True)
class Ref:
    """One value of the output of a step. sources: the last of them that ran gives it. EVENT is the event of the trigger, VARS the table [vars], NOW the time."""

    sources: tuple[str, ...]
    path: tuple[str | int, ...] = ()
    as_json: bool = False


@dataclass(frozen=True)
class Unknown:
    """An expression of the source that nobody converted. A real run stops there."""

    text: str


@dataclass(frozen=True)
class Either:
    """The first of these values that is there and is not empty."""

    parts: tuple["Value", ...]


@dataclass(frozen=True)
class Text:
    parts: tuple["str | Ref | Unknown | Either", ...]


type Value = None | bool | int | float | str | Ref | Unknown | Either | Text | list["Value"] | dict[str, "Value"]
type Operator = Literal["==", "!=", ">", "<", ">=", "<=", "contains", "starts", "ends", "matches", "exists", "empty", "true"]


def first(table: dict[str, Any], *keys: str) -> Any:
    """The first of these keys that has a value."""
    return next((table[key] for key in keys if table.get(key) not in (None, "")), None)


@dataclass(frozen=True)
class Test:
    op: Operator
    left: Value
    right: Value = None


@dataclass(frozen=True)
class Logic:
    op: Literal["and", "or", "not"]
    parts: tuple["Condition", ...]


type Condition = Test | Logic | Unknown | bool
type Kind = Literal["request", "command", "set", "choose", "agent", "approve", "join", "manual"]


@dataclass
class Edge:
    target: str
    case: str | None = None  # of a step that selects


@dataclass
class Step:
    id: str
    label: str
    kind: Kind
    type: str  # the name of the node in the source, for the report
    next: list[Edge] = field(default_factory=list)
    connection: str = ""
    method: str = ""
    path: Text = Text(())
    args: dict[str, Value] = field(default_factory=dict)  # query, json, form, or the arguments of a different connection
    undo: str | None = None  # the lines of the undo handler, if unop knows them
    irreversible: bool = False
    fields: Value = None  # set: the output. command: the script
    cases: list[tuple[str, Condition]] = field(default_factory=list)
    prompt: Value = None
    answer: dict[str, str] = field(default_factory=dict)  # agent: the fields of the answer, with a Python type
    note: str = ""


@dataclass
class Connection:
    name: str
    base_url: str
    preset: str | None = None  # a pack of unop-connectors
    type: str = "http"
    secret_ref: str | None = None
    secret_header: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    methods: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


@dataclass
class Trigger:
    label: str
    type: str
    kind: str  # webhook, cron, manual, or the name of the product
    detail: str = ""
    plugin: str = ""  # the lines of config.toml that turn it on
    first: list[str] = field(default_factory=list)


@dataclass
class Node:
    """One item of the source, and what became of it. Each node of a source has exactly one."""

    label: str
    type: str
    result: Literal["step", "part", "trigger", "note", "manual"] = "manual"
    detail: str = "unop-import does not know this type"
    step: str = ""  # the name that is ready for its step


@dataclass
class Manual:
    label: str
    why: str
    source: str = ""


@dataclass
class WorkflowIR:
    name: str
    source_format: str
    triggers: list[Trigger] = field(default_factory=list)
    connections: dict[str, Connection] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=list)
    nodes: list[Node] = field(default_factory=list)
    manual_items: list[Manual] = field(default_factory=list)
    vars: dict[str, Value] = field(default_factory=dict)
    runner: tuple[str, str, dict[str, str]] | None = None  # name, model, its settings
    notes: list[str] = field(default_factory=list)
    layout: Any = None  # graph.Layout

    @property
    def pack_refs(self) -> list[str]:
        return sorted({f"pack:{row.preset}" for row in self.connections.values() if row.preset})

    @property
    def approvals(self) -> list[Step]:
        return [step for step in self.steps if step.kind == "approve"]

    @property
    def parallel_routes(self) -> list[tuple[str, list[str]]]:
        found = []
        for step in self.steps:
            for case in dict.fromkeys(edge.case for edge in step.next):
                if len(targets := [edge.target for edge in step.next if edge.case == case]) > 1:
                    found.append((step.id, targets))
        return found


def changes(step: Step) -> bool:
    return step.method.upper() not in ("GET", "HEAD", "OPTIONS", "SEARCH", "WALK", "QUERY")


def identifier(label: str, prefix: str = "step") -> str:
    """A Python name for each label, also with emojis and punctuation."""
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    plain = re.sub(r"[^a-z0-9]+", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z][a-z])", "_", plain).lower()).strip("_")[:48].strip("_")
    return plain if plain and not plain[0].isdigit() else f"{prefix}_{plain}".strip("_")


def unique(name: str, used: set[str], sign: str = "_") -> str:
    import keyword

    found, number = name, 2
    while found in used or found in RESERVED or keyword.iskeyword(found):
        found, number = f"{name}{sign}{number}", number + 1
    used.add(found)
    return found


def walk(value: Any) -> Iterator[Any]:
    """Each value in a value or condition, from the outside to the inside."""
    yield value
    if isinstance(value, dict):
        inner: Sequence[Any] = list(value.values())
    elif isinstance(value, (list, tuple)):
        inner = value
    elif isinstance(value, (Text, Logic, Either)):
        inner = value.parts
    elif isinstance(value, Test):
        inner = (value.left, value.right)
    else:
        return
    for item in inner:
        yield from walk(item)


def values(step: Step) -> list[Any]:
    return [step.path, step.args, step.fields, [condition for _, condition in step.cases], step.prompt]


def change(value: Any, new: Callable[[Any], Any]) -> Any:
    """The same value with new(item) for each Ref and Unknown."""
    if isinstance(value, (Ref, Unknown)):
        return new(value)
    if isinstance(value, dict):
        return {key: change(item, new) for key, item in value.items()}
    if isinstance(value, list):
        return [change(item, new) for item in value]
    if isinstance(value, (Text, Logic, Either)):
        return type(value)(**{**value.__dict__, "parts": tuple(change(item, new) for item in value.parts)})
    if isinstance(value, Test):
        return Test(value.op, change(value.left, new), change(value.right, new))
    return value


def text(*parts: "str | Ref | Unknown | Either") -> Value:
    """The shortest value for these parts: a text without data is a str, and one Ref alone keeps its type."""
    found: list[str | Ref | Unknown | Either] = []
    for part in parts:
        if isinstance(part, str) and found and isinstance(found[-1], str):
            found[-1] += part
        elif part != "":
            found.append(part)
    return "" if not found else found[0] if len(found) == 1 else Text(tuple(found))


def parts(value: Value) -> tuple["str | Ref | Unknown | Either", ...]:
    return value.parts if isinstance(value, Text) else (value,) if isinstance(value, (Ref, Unknown, Either)) else (value if isinstance(value, str) else "" if value is None else str(value),)


class ImportProblem(Exception):
    """The file is not a workflow that unop-import can read. The text has no secret."""


__all__ = ["EVENT", "NOW", "VARS", "Condition", "Connection", "Edge", "Either", "ImportProblem", "Logic", "Manual", "Node", "Ref", "Scrubber", "Step", "Test", "Text", "Trigger", "Unknown", "Value", "WorkflowIR",
           "change", "changes", "identifier", "parts", "text", "unique", "values", "walk"]
