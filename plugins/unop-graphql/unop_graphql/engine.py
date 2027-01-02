"""One GraphQL query on one local journal. SQLite opens the file with mode=ro, and the schema has no mutation."""

import contextlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from graphql import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    GraphQLResolveInfo,
    OperationDefinitionNode,
    OperationType,
    build_schema,
    execute_sync,
    parse,
    validate,
)
from unop import journal, retention
from unop.blobs import Blobs
from unop.defaults.secrets import Redactor
from unop.journal import ADDED

MAX_DEPTH = 10
MAX_FIELDS = 500  # with the fields of each use of a fragment
MAX_TOKENS = 2000
MAX_TEXT = 20_000
MAX_LIMIT = 200  # rows of one list
MAX_ROWS = 5000  # rows of one query
MAX_S = 5.0
MAX_COLD = 256 << 20  # bytes of the archives that one query reads, uncompressed

SCHEMA = f'''"""A JSON value of the journal. The journal contains no secret value."""
scalar JSON

type Query {{
  "Newest first. A limit is 1 to {MAX_LIMIT}. Use the createdAt of the last row as 'before' for the next page."
  runs(state: String, workflow: String, before: Float, limit: Int = 50, includeArchived: Boolean = false): [Run!]!
  "includeArchived: also read the archives in archive_dir of this computer. The journal has priority"
  run(id: ID!, includeArchived: Boolean = false): Run
  attempts(runId: ID, step: String, state: String, limit: Int = 50): [Attempt!]!
  calls(runId: ID, state: String, risk: String, limit: Int = 50): [Call!]!
  approvals(runId: ID, state: String, limit: Int = 50): [Approval!]!
  "Oldest first. Use the last seq as 'after' for the next page."
  events(runId: ID, type: String, after: Int = 0, limit: Int = 50, includeArchived: Boolean = false): [Event!]!
  summary: Summary!
}}

type Run {{
  runId: ID!
  workflow: String!
  state: String!
  "none, pause, or kill"
  control: String!
  parentRunId: ID
  createdAt: Float!
  "Seconds since 1970. null: not measured, or not ended"
  startedAt: Float
  endedAt: Float
  "Wall time, with the time that a person needed to decide. The numbers are whole, but can be larger than an Int"
  durationMs: Float
  "The part of durationMs in which a person had to decide or to resume. For a call: the time before it was sent"
  waitMs: Float
  execMs: Float
  "Tokens of the agent calls that completed. null: the model gave no number"
  inputTokens: Float
  outputTokens: Float
  "The model that answered. Several models have a comma between them"
  reportedModel: String
  input: JSON
  output: JSON
  "Why the run failed, or why it needs a person"
  error: String
  attempts(step: String, state: String, limit: Int = 50): [Attempt!]!
  calls(state: String, risk: String, limit: Int = 50): [Call!]!
  approvals(state: String, limit: Int = 50): [Approval!]!
  events(type: String, after: Int = 0, limit: Int = 50): [Event!]!
}}

type Attempt {{
  attemptId: ID!
  runId: ID!
  step: String!
  attempt: Int!
  state: String!
  "Seconds since 1970. null: not measured, or not ended"
  startedAt: Float
  endedAt: Float
  "Wall time, with the time that a person needed to decide. The numbers are whole, but can be larger than an Int"
  durationMs: Float
  "The part of durationMs in which a person had to decide or to resume. For a call: the time before it was sent"
  waitMs: Float
  execMs: Float
  "Tokens of the agent calls that completed. null: the model gave no number"
  inputTokens: Float
  outputTokens: Float
  "The model that answered. Several models have a comma between them"
  reportedModel: String
  output: JSON
  error: String
  calls(state: String, risk: String, limit: Int = 50): [Call!]!
}}

type Call {{
  callId: ID!
  attemptId: ID!
  runId: ID!
  step: String!
  state: String!
  "read or mutate"
  risk: String!
  request: JSON!
  response: JSON
  undo: String
  irreversible: Boolean!
  "The time when the request was sent"
  startedAt: Float
  endedAt: Float
  durationMs: Float
  "The part of durationMs in which a person had to decide or to resume. For a call: the time before it was sent"
  waitMs: Float
  execMs: Float
  approvals: [Approval!]!
}}

type Approval {{
  approvalId: ID!
  callId: ID!
  runId: ID!
  step: String!
  state: String!
  actor: String
  "Seconds since 1970"
  expiresAt: Float!
}}

type Event {{
  seq: Int!
  runId: ID!
  type: String!
  payload: JSON!
  at: Float!
}}

type Summary {{
  runs: Int!
  byState: [Count!]!
  byWorkflow: [Count!]!
  "Runs that ended. null: no such run"
  averageDurationMs: Float
  maximumDurationMs: Float
  averageExecMs: Float
  totalDurationMs: Float!
  totalWaitMs: Float!
  totalExecMs: Float!
  inputTokens: Float!
  outputTokens: Float!
}}

type Count {{
  key: String!
  count: Int!
}}
'''
_schema = build_schema(SCHEMA)
_JSON = ("input", "output", "request", "response", "payload")
_TIMES = "{0}.started_at AS startedAt, {0}.ended_at AS endedAt, {0}.duration_ms AS durationMs, {0}.wait_ms AS waitMs, {0}.exec_ms AS execMs"
_USAGE = "{0}.input_tokens AS inputTokens, {0}.output_tokens AS outputTokens, {0}.reported_model AS reportedModel"
_STEP = "step_attempts a ON a.attempt_id = c.attempt_id"
# Name: columns and tables, order, and the column of each argument.
_LISTS: dict[str, tuple[str, str, Mapping[str, str]]] = {
    "runs": (f"{_TIMES.format('r')}, {_USAGE.format('r')}, r.run_id AS runId, r.workflow_id AS workflow, r.state, r.control, r.parent_run_id AS parentRunId, r.created_at AS createdAt, r.input, r.output,"
             " (SELECT e.payload ->> 'error' FROM events e WHERE e.run_id = r.run_id AND e.type = 'run.' || r.state ORDER BY e.seq DESC LIMIT 1) AS error FROM runs r",
             "r.created_at DESC, r.run_id DESC", {"runId": "r.run_id =", "state": "r.state =", "workflow": "r.workflow_id =", "before": "r.created_at <"}),
    "attempts": (f"{_TIMES.format('a')}, {_USAGE.format('a')}, a.attempt_id AS attemptId, a.run_id AS runId, a.step_id AS step, a.attempt_no AS attempt, a.state, a.output, a.error FROM step_attempts a",
                 "a.rowid", {"runId": "a.run_id =", "step": "a.step_id =", "state": "a.state ="}),
    "calls": (f"{_TIMES.format('c')}, c.call_id AS callId, c.attempt_id AS attemptId, a.run_id AS runId, a.step_id AS step, c.state, c.risk, c.request, c.response, c.undo_handler AS undo,"
              f" c.irreversible FROM tool_calls c JOIN {_STEP}",
              "c.rowid", {"runId": "a.run_id =", "attemptId": "c.attempt_id =", "state": "c.state =", "risk": "c.risk ="}),
    "approvals": ("p.approval_id AS approvalId, p.call_id AS callId, a.run_id AS runId, a.step_id AS step, p.state, p.actor, p.expires_at AS expiresAt"
                  f" FROM approvals p JOIN tool_calls c USING (call_id) JOIN {_STEP}",
                  "p.rowid", {"runId": "a.run_id =", "callId": "p.call_id =", "state": "p.state ="}),
    "events": ("e.seq, e.run_id AS runId, e.type, e.payload, e.at FROM events e", "e.seq", {"runId": "e.run_id =", "type": "e.type =", "after": "e.seq >"})}


class Refused(Exception):
    """The query is not permitted. Its text is the message for the client."""


def _measure(document: DocumentNode) -> None:
    """Refuse a query that is too deep or too large. It counts introspection fields and the fields of each fragment use."""
    fragments = {node.name.value: node for node in document.definitions if isinstance(node, FragmentDefinitionNode)}
    known: dict[str, tuple[int, int]] = {}

    def size(node: Any, active: tuple[str, ...]) -> tuple[int, int]:
        depth = fields = 0
        for item in node.selection_set.selections if node.selection_set else ():
            if isinstance(item, FragmentSpreadNode):
                name = item.name.value
                if name in active:
                    raise Refused(f"fragment {name} uses itself")
                if name not in known:
                    known[name] = size(fragments[name], (*active, name)) if name in fragments else (0, 0)
                inner = known[name]
            else:
                inner = size(item, active)
                if isinstance(item, FieldNode):
                    inner = inner[0] + 1, inner[1] + 1
            depth, fields = max(depth, inner[0]), fields + inner[1]
        return depth, fields

    for node in document.definitions:
        if isinstance(node, OperationDefinitionNode):
            if node.operation is not OperationType.QUERY:
                raise Refused(f"a {node.operation.value} is not permitted. The journal is read-only here")
        elif not isinstance(node, FragmentDefinitionNode):
            raise Refused("only queries and fragments are permitted")
        depth, fields = size(node, (node.name.value,) if isinstance(node, FragmentDefinitionNode) else ())
        if depth > MAX_DEPTH:
            raise Refused(f"the query has {depth} levels. The limit is {MAX_DEPTH}")
        if fields > MAX_FIELDS:
            raise Refused(f"the query has {fields} fields. The limit is {MAX_FIELDS}")


def connect(root: Path) -> sqlite3.Connection:
    path = (root / ".runtime/journal.db").resolve()
    if not path.is_file():
        raise Refused(f"no journal in {path.parent}")
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    return connection


class _Reader:
    """The resolvers of one query. All reads are in one transaction, thus they show one moment.

    shortcut: one SELECT for each parent row, and events has no index on run_id. MAX_ROWS and MAX_S stop a slow query.
    """

    def __init__(self, connection: sqlite3.Connection, root: Path, hot: "_Reader | None" = None) -> None:
        self._connection, self._root = connection, root
        self._deadline: float = hot._deadline if hot else time.monotonic() + MAX_S
        self._count: list[int] = hot._count if hot else [0]  # one number for the journal and the archives
        self._blobs = Blobs(root / ".runtime/blobs")
        self._cold: dict[str | None, _Reader] = {}  # one for each run ID that the query names, and one for all runs
        connection.set_progress_handler(lambda: time.monotonic() > self._deadline, 10_000)  # one slow SELECT
        # A journal that an older version of unop wrote. This connection cannot change it, thus the value is NULL.
        self._absent = {f"{alias}.{name}": "NULL" for alias, table in (("r", "runs"), ("a", "step_attempts"), ("c", "tool_calls"))
                        for name in ADDED[table].keys() - {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}}

    def _execute(self, sql: str, *args: Any) -> Any:
        return self._connection.execute(re.sub(r"\b[rac]\.\w+", lambda match: self._absent.get(match[0], match[0]), sql) if self._absent else sql, args)

    def _check_time(self) -> None:
        if time.monotonic() > self._deadline:  # many small SELECTs, or a large archive
            raise GraphQLError(f"the query needs more than {MAX_S:g} seconds")

    def archived(self, run_id: str | None) -> "_Reader":
        """The runs that only an archive has, in a database in memory. Thus the same SELECT and the same limits apply.

        shortcut: each query reads the files again. If MAX_S or MAX_COLD stops it, load the archives into a database of your own.
        """
        if run_id in self._cold:
            return self._cold[run_id]
        memory = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        memory.row_factory = sqlite3.Row
        # Two journals can use the same seq: a person can delete a journal and keep its archives.
        memory.executescript(journal.SCHEMA.replace("seq INTEGER PRIMARY KEY AUTOINCREMENT", "seq INTEGER") + "".join(
            f"ALTER TABLE {table} ADD COLUMN {name} {type};" for table, columns in ADDED.items() for name, type in columns.items()))
        seen = {row["run_id"] for row in self._connection.execute("SELECT run_id FROM runs")}
        size = 0
        for path in reversed(retention.files(retention.folder(self._root, retention.settings()))):  # the newest file has the last state of a run
            if run_id in seen:
                break
            for line in retention.lines(path, MAX_COLD + 1):
                self._check_time()
                size += len(line)
                if size > MAX_COLD:
                    raise GraphQLError(f"the archives have more than {MAX_COLD >> 20} MiB. Move old files out of archive_dir")
                value = retention.parse(line, path.name)
                name = value["run"]["run_id"]
                if name not in seen and run_id in (None, name):
                    seen.add(name)
                    self._insert(memory, value)
        self._cold[run_id] = _Reader(memory, self._root, self)
        return self._cold[run_id]

    @staticmethod
    def _insert(memory: sqlite3.Connection, value: Mapping[str, Any]) -> None:
        for table, rows in {"runs": [value["run"]], "step_attempts": value["attempts"], "tool_calls": value["calls"], "approvals": value["approvals"], "events": value["events"]}.items():
            columns = [row["name"] for row in memory.execute(f"PRAGMA table_info({table})")]
            memory.executemany(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", [[row.get(name) for name in columns] for row in rows])

    def rows(self, name: str, limit: int | None, includeArchived: bool = False, **filters: Any) -> list[dict[str, Any]]:
        if limit is None or not 1 <= limit <= MAX_LIMIT:
            raise GraphQLError(f"limit must be 1 to {MAX_LIMIT}")
        found = self._select(name, limit, **filters)
        if includeArchived:
            found += self.archived(filters.get("runId"))._select(name, limit, **filters)
            found.sort(key=lambda row: (row["createdAt"], row["runId"]) if name == "runs" else row["seq"], reverse=name == "runs")
        return found[:limit]

    def _select(self, name: str, limit: int, **filters: Any) -> list[dict[str, Any]]:
        self._check_time()
        columns, order, tests = _LISTS[name]
        used = {key: value for key, value in filters.items() if value is not None}
        where = " AND ".join(f"{tests[key]} ?" for key in used) or "1"
        found = [dict(row) for row in self._execute(
            f"SELECT {columns} WHERE {where} ORDER BY {order} LIMIT ?", *used.values(), limit)]
        self._count[0] += len(found)
        if self._count[0] > MAX_ROWS:
            raise GraphQLError(f"the query reads more than {MAX_ROWS} rows. Use smaller limits")
        for row in found:
            for key in _JSON:
                if row.get(key) is not None:
                    row[key] = json.loads(self._blobs.unpack(row[key]))
        return [self._with_children(name, row) for row in found]

    def _with_children(self, name: str, row: dict[str, Any]) -> dict[str, Any]:
        """Add the lists of a row. The executor calls one only if the query names it."""
        children, key = {"runs": (("attempts", "calls", "approvals", "events"), "runId"), "attempts": (("calls",), "attemptId"),
                         "calls": (("approvals",), "callId")}.get(name, ((), ""))
        return row | {child: self.field(child, **{key: row[key]}) for child in children}

    def field(self, name: str, **fixed: Any) -> Callable[..., list[dict[str, Any]]]:
        def resolve(info: GraphQLResolveInfo[Any], limit: int = MAX_LIMIT, **filters: Any) -> list[dict[str, Any]]:
            return self.rows(name, limit, **filters, **fixed)
        return resolve

    def run(self, info: GraphQLResolveInfo[Any], id: str, includeArchived: bool = False) -> dict[str, Any] | None:
        return next(iter(self.rows("runs", 1, includeArchived, runId=id)), None)

    def summary(self, info: GraphQLResolveInfo[Any]) -> dict[str, Any]:
        def counts(column: str) -> Callable[..., list[dict[str, Any]]]:
            return lambda info: [dict(row) for row in self._connection.execute(
                f"SELECT {column} AS key, count(*) AS count FROM runs GROUP BY {column} ORDER BY count DESC, key LIMIT {MAX_LIMIT}")]
        def one(value: str) -> Callable[..., Any]:
            return lambda info: self._execute(f"SELECT {value} FROM runs r").fetchone()[0]
        return {"averageDurationMs": one("avg(r.duration_ms)"), "maximumDurationMs": one("max(r.duration_ms)"), "averageExecMs": one("avg(r.exec_ms)"), "totalDurationMs": one("total(r.duration_ms)"),
                "totalWaitMs": one("total(r.wait_ms)"), "totalExecMs": one("total(r.exec_ms)"),
                "inputTokens": one("total(r.input_tokens)"), "outputTokens": one("total(r.output_tokens)"),
                "runs": lambda info: self._connection.execute("SELECT count(*) FROM runs").fetchone()[0],
                "byState": counts("state"), "byWorkflow": counts("workflow_id")}

    def redactor(self, hidden: Sequence[str]) -> Redactor:
        """A second check. The journal has no secret values, but a value can be in a text from before its reference was used."""
        found = self._connection.execute("SELECT DISTINCT request ->> 'secret_ref' FROM tool_calls WHERE request ->> 'secret_ref' LIKE 'env://%'")
        return Redactor([*hidden, *(value for (ref,) in found if (value := os.environ.get(re.sub(r"^env://", "", ref))))])


def run(root: Path, query: str, variables: Mapping[str, Any] | None = None, operation: str | None = None,
        hidden: Sequence[str] = ()) -> dict[str, Any]:
    """Return {"data": ...} and, after an error, {"errors": [...]}. An error before the execution gives no "data"."""
    try:
        if len(query) > MAX_TEXT:
            raise Refused(f"the query is longer than {MAX_TEXT} characters")
        document = parse(query, max_tokens=MAX_TOKENS, no_location=False)
        _measure(document)
        if errors := validate(_schema, document):
            return _clean(Redactor(hidden), {"errors": [error.formatted for error in errors]})
        with contextlib.closing(connect(root)) as connection:
            connection.execute("BEGIN")
            reader = _Reader(connection, root)
            redactor = reader.redactor(hidden)
            root_value = {name: reader.field(name) for name in _LISTS} | {"run": reader.run, "summary": reader.summary}
            result = execute_sync(_schema, document, root_value, variable_values=dict(variables or {}), operation_name=operation)
            return _clean(redactor, dict(result.formatted))
    except (Refused, GraphQLError) as error:
        return _clean(Redactor(hidden), {"errors": [error.formatted if isinstance(error, GraphQLError) else {"message": str(error)}]})
    except RecursionError:
        return {"errors": [{"message": f"the query has too many levels. The limit is {MAX_DEPTH}"}]}
    except sqlite3.Error as error:
        return {"errors": [{"message": f"cannot read the journal: {error}"}]}


def _clean(redactor: Redactor, answer: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = redactor.clean(answer)
    return cleaned
