"""One workspace: workflow discovery, journal reads, and child processes of the unop command."""

import ast
import contextlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from unop import ballot, docs, hooks, runtime, storage, system
from unop.journal import TIMES, USAGE, Halted, Journal, Row
from unop.manifest import Manifest, ManifestError, is_workflow, load
from unop_ui import words

CLI = (sys.executable, "-P", *hooks.CLI[1:])  # -P: a json.py in the workspace must not replace a module
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}", re.A)
ACTOR: ContextVar[str | None] = ContextVar("actor", default=None)  # the person who sent the request that this thread does
METRICS = (*TIMES, *USAGE)
MAX_CHILDREN = 16
MAX_FILES = 20_000
MAX_SOURCE = 1024 * 1024
START_S = 20.0  # maximum time to wait for the journal row of a new run
STOP_S = 10.0
COMMAND_S = 60.0
NOT_ACCEPTED = 77
STOPPED = ("WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR")  # no process owns the run


class Busy(Exception):
    """The maximum number of child processes is active, or the daemon stops."""


class Rejected(Exception):
    """The unop command refused the request."""


def _object(text: str) -> dict[str, Any]:
    with contextlib.suppress(ValueError):
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    return {}


def _reason(stderr: str) -> str:
    """Return the message of the unop command. Other lines can come from the workflow, thus from any source."""
    return next((line[6:] for line in reversed(stderr.splitlines()) if line.startswith("unop: ")), "the command failed")


def _steps(source: bytes) -> list[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    calls = [d for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
             for d in node.decorator_list if isinstance(d, ast.Call)]
    return [call.args[0].value for call in calls if isinstance(call.func, ast.Attribute) and call.func.attr == "step"
            and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)]


def _times(events: Iterable[Any]) -> dict[str, float]:
    """The working time of each attempt that is not RUNNING now, without the time that it waited for a person."""
    total: dict[str, float] = {}
    since: dict[str, float] = {}
    for event in events:
        id = event["attempt"]
        if id in since:
            total[id] = total.get(id, 0.0) + event["at"] - since.pop(id)
        if event["type"] == "attempt.RUNNING":
            since[id] = event["at"]
    return {id: round(value, 3) for id, value in total.items() if id not in since}


def _decision(row: Any) -> str | None:
    """APPROVED or DENIED by a person or by an approval driver, or EXPIRED. None: open, or refused by a rule."""
    if row["state"] in ("GRANTED", "CONSUMED"):
        return "APPROVED"
    return "EXPIRED" if row["state"] == "EXPIRED" else "DENIED" if row["state"] == "DENIED" and row["actor"] else None


def _agent(call: Row) -> dict[str, Any]:
    """Mark a model call, and count its tokens."""
    if json.loads(call["request"])["connection"] != "agent":
        return {}
    usage = (json.loads(call["response"] or "null") or {}).get("usage") or {}
    return {"agent": True, "tokens": sum(value for key, value in usage.items() if key in ("input_tokens", "output_tokens") and isinstance(value, int))}


class Child:
    """One unop process. It has its own process group, so Ctrl-C in the terminal does not reach it directly."""

    def __init__(self, argv: Sequence[str], root: Path, stdin: str | None) -> None:
        self.process = subprocess.Popen(argv, cwd=root, encoding="utf-8", **system.GROUP, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE)
        self.done = threading.Event()
        self.code = -1
        self.out = self.err = ""
        self._stdin = stdin

    def wait(self) -> None:
        try:
            self.out, self.err = self.process.communicate(self._stdin)
            self.code = self.process.returncode
        finally:  # else the request, and the stop of the server, wait for ever
            self.done.set()

    def stop(self, *, force: bool) -> None:
        system.stop_tree(self.process.pid, force=force)


def pack_names(manifest: Manifest) -> dict[str, str]:
    """For each connection that comes from a pack: the name of the pack."""
    found = {name: pack.ref for pack in manifest.packs for name in pack.connections}
    return found | {alias.name: found[alias.use] for alias in manifest.aliases if alias.use in found}


class Workspace:
    def __init__(self, root: Path, cli: Sequence[str] = CLI) -> None:
        self.root = root.resolve()
        self._cli = cli
        self._reader = ThreadPoolExecutor(1, "journal")  # a SQLite connection belongs to one thread
        self._journal: Journal | None = None
        self._lock = threading.Lock()
        self._children: set[Child] = set()
        self._claimed: set[str] = set()
        self._closed = False

    # Workflows. Discovery never executes a file.

    def files(self, suffix: str) -> list[Path]:
        """shortcut: a workspace with more than MAX_FILES files is not searched fully."""
        found: list[Path] = []
        count = 0
        for directory, names, files in os.walk(self.root):
            names[:] = sorted(name for name in names if not name.startswith(".") and name not in ("node_modules", "__pycache__"))
            count += len(files)
            if count > MAX_FILES:
                break
            found += [Path(directory, name) for name in sorted(files) if name.endswith(suffix)]
        return found

    def manifests(self) -> dict[str, Manifest | ManifestError]:
        """Map each workflow path, relative to the root, to its manifest."""
        found: dict[str, Manifest | ManifestError] = {}
        for path in self.files(".py"):
            try:
                if not path.resolve().is_relative_to(self.root) or path.stat().st_size > MAX_SOURCE:
                    continue
                source = path.read_bytes()
                if not is_workflow(source):
                    continue
                name = path.relative_to(self.root).as_posix()
                found[name] = load(path)
            except ManifestError as error:
                found[name] = error
            except (OSError, ValueError):  # for example, the file is not UTF-8
                continue
        return found

    def workflows(self) -> list[dict[str, Any]]:
        return [{"name": Path(path).stem, "path": path, "steps": [], "error": str(item)} if isinstance(item, ManifestError)
                else {"name": item.name, "path": path, "steps": _steps(item.workflow_path.read_bytes())}
                for path, item in self.manifests().items()]

    def connections(self) -> dict[str, Any]:
        """The connections and packs that the workflows name. A secret_ref is the name of a secret, never its value."""
        found: dict[str, dict[str, Any]] = {}
        packs: dict[str, dict[str, Any]] = {}
        for path, item in self.manifests().items():
            if isinstance(item, ManifestError):
                continue
            source = pack_names(item)
            for pack in item.packs:
                packs.setdefault(pack.digest, {"ref": pack.ref, "digest": pack.digest, "connections": list(pack.connections), "workflows": []})["workflows"].append(path)
            tables = item.data.get("connections")
            for name, table in (tables if isinstance(tables, dict) else {}).items():
                if not isinstance(table, dict):
                    continue
                row = {"name": name, "type": str(table.get("type", "http")), "base_url": str(table.get("base_url", "")), "secret_ref": str(table["secret_ref"]) if table.get("secret_ref") else None,
                       "pack": source.get(name)}
                methods = table.get("methods")
                shown = found.setdefault(json.dumps(row), row | {"methods": [], "workflows": []})
                shown["methods"] = sorted({*shown["methods"], *map(str, methods if isinstance(methods, list) else [])})
                shown["workflows"].append(path)
        return {"connections": sorted(found.values(), key=lambda row: (row["name"], row["base_url"])), "packs": list(packs.values())}

    def workflow(self, path: object) -> Path:
        """Return the file of a discovered workflow. This check also stops a path outside the root."""
        if not isinstance(path, str) or path not in self.manifests():
            raise LookupError("no such workflow")
        return (self.root / path).resolve()

    # Journal reads.

    def _read[T](self, function: Callable[[Journal], T], default: T) -> T:
        def work() -> T:
            if self._journal is None:
                if not storage.exists(self.root / ".runtime"):
                    return default
                self._journal = storage.journal(self.root / ".runtime")
            return function(self._journal)

        return self._reader.submit(work).result()

    def _rows(self, sql: str, *args: Any) -> list[Row]:
        return self._read(lambda journal: [journal.unpack(dict(row)) for row in journal.connection.execute(sql, args)], [])

    def runs(self, limit: int) -> list[Row]:
        """The newest runs, and each older run that needs a person. failed_steps: how often an attempt of each step failed."""
        rows = self._rows(
            f"SELECT run_id, workflow_id AS workflow, state, control, created_at, {', '.join(METRICS)} FROM runs WHERE rowid IN"
            " (SELECT rowid FROM runs ORDER BY rowid DESC LIMIT ?) OR state IN"
            " ('WAITING_APPROVAL', 'PAUSED', 'NEEDS_OPERATOR', 'ROLLBACK_FAILED') ORDER BY rowid DESC", limit)
        failed: dict[str, dict[str, int]] = {}
        if rows:
            for row in self._rows(
                    "SELECT e.run_id, a.step_id AS step, count(*) AS count FROM events e JOIN step_attempts a ON a.attempt_id = e.payload ->> 'attempt'"
                    f" WHERE e.type IN ('attempt.FAILED_CLEAN', 'attempt.FAILED_DIRTY') AND e.run_id IN ({', '.join('?' * len(rows))}) GROUP BY e.run_id, a.step_id",
                    *(row["run_id"] for row in rows)):
                failed.setdefault(row["run_id"], {})[row["step"]] = row["count"]
        return [row | {"failed_steps": failed.get(row["run_id"], {})} for row in rows]

    def approvals(self) -> list[Row]:
        """The open approvals of all runs. A run with a stop request cannot use an approval."""
        rows = self._rows(
            "SELECT p.approval_id, a.run_id, r.workflow_id AS workflow, a.step_id AS step, c.request, c.undo_handler AS undo,"
            " p.expires_at FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a USING (attempt_id)"
            " JOIN runs r USING (run_id) WHERE p.state = 'PENDING' AND p.expires_at > ? AND r.state = 'WAITING_APPROVAL'"
            " AND r.control != 'kill' ORDER BY p.expires_at, p.rowid", time.time())
        return [self._explained(row | {"request": json.loads(row["request"])}) for row in rows]

    def _explained(self, row: Row) -> Row:
        """Add the request in words, and the state of the gates if the approval has more than one."""
        def gates(journal: Journal) -> dict[str, Any] | None:
            try:
                return ballot.status(journal, row["approval_id"])
            except Exception as error:  # the page must show the approval also if a setting of a gate is wrong
                return {"error": f"{type(error).__name__}: {error}"}

        asked = row["request"]
        says = "Answer a question of the workflow" if asked["connection"] == "ctx.approve" else words.request(asked["op"], asked["target"])
        return row | {"says": says, "gates": self._read(gates, None)}

    def halted(self) -> bool:
        def work(journal: Journal) -> bool:
            try:
                journal.check_halt()
            except Halted:
                return True
            return False

        return self._read(work, False)

    def run(self, run_id: str) -> dict[str, Any]:
        def work(journal: Journal) -> dict[str, Any] | None:
            run = journal.run(run_id)
            attempts = journal.attempts(run_id)
            errors = [row["error"] for row in attempts if row["error"]]
            times = _times(journal.connection.execute(
                "SELECT payload ->> 'attempt' AS attempt, type, at FROM events WHERE run_id = ? AND type LIKE 'attempt.%' ORDER BY seq", (run_id,)))
            decisions = {row["call_id"]: (_decision(row), row["actor"]) for row in journal.connection.execute(
                "SELECT p.call_id, p.state, p.actor FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a USING (attempt_id)"
                " WHERE a.run_id = ?", (run_id,))}
            return {
                "run_id": run_id, "workflow": run["workflow_id"], "state": run["state"], "control": run["control"],
                "created_at": run["created_at"], "code_digest": run["code_digest"], "manifest_digest": run["manifest_digest"],
                "output": json.loads(run["output"] or "null"), **{name: run[name] for name in METRICS},
                "error": None if run["state"] == "SUCCEEDED" else errors[-1] if errors else journal.reason(run_id),
                "steps": [{"step": row["step_id"], "state": row["state"], "attempt": row["attempt_no"], "error": row["error"],
                           "cached": row["pinned_from"] is not None, "duration_s": times.get(row["attempt_id"]), **{name: row[name] for name in METRICS},
                           "calls": [{"call_id": call["call_id"], "state": call["state"], "risk": call["risk"],
                                      "request": json.loads(call["request"]), "undo": call["undo_handler"],
                                      "decision": (said := decisions.get(call["call_id"], (None, None)))[0], "decided_by": said[1] if said[0] in ("APPROVED", "DENIED") else None} | _agent(call)
                                     for call in journal.calls(row["attempt_id"])]} for row in attempts],
                "approvals": [{"approval_id": row["approval_id"], "run_id": run_id, "step": row["step_id"], "request": json.loads(row["request"]),
                               "undo": row["undo_handler"], "expires_at": row["expires_at"]}
                              for row in journal.pending_approvals(run_id)],
                "steers": [{"message": row["message"], "created_at": row["created_at"], "state": {
                    None: "WAITING", "refused": "REFUSED"}.get(row["consumed_by"], "GIVEN")} for row in journal.steers(run_id)]}

        result = self._read(work, None)
        if result is None:
            raise LookupError(f"run {run_id} does not exist")
        return result | {"approvals": [self._explained(row) for row in result["approvals"]]}

    def run_events(self, run_id: str) -> list[dict[str, Any]]:
        """The newest events of one run."""
        rows = self._rows("SELECT seq, run_id, type, payload, at FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 500", self._row(run_id)["run_id"])
        return [row | {"payload": json.loads(row["payload"])} for row in reversed(rows)]

    def audit(self, limit: int) -> list[Row]:
        """Who decided, steered, settled, or stopped something. Newest first."""
        rows = self._rows(
            "SELECT e.seq, e.at, e.run_id, r.workflow_id AS workflow, e.type, e.payload FROM events e LEFT JOIN runs r ON r.run_id = e.run_id"
            " WHERE e.type LIKE 'approval.%' OR e.type LIKE 'control.%' OR e.type = 'run.steer' OR e.type = 'run.ROLLING_BACK' OR e.payload ->> 'settled_by' IS NOT NULL"
            " ORDER BY e.seq DESC LIMIT ?", limit)
        found = []
        for row in rows:
            payload = json.loads(row.pop("payload"))
            who = payload.get("settled_by") or payload.get("principal") or payload.get("actor")
            said = "settled as applied" if row["type"] == "call.APPLIED" else "settled as failed" if row["type"] == "call.FAILED" else payload.get("message") or payload.get("gate")
            found.append(row | {"actor": who, "detail": None if said is None else str(said)})
        return found

    def changes(self, after: int, limit: int) -> list[Row]:
        """The events that GET /metrics counts. new: this event started the run. first: the run did not end before it."""
        return self._rows(
            "SELECT e.seq, e.type, r.workflow_id AS workflow, r.exec_ms, r.wait_ms, a.step_id AS step, e.payload ->> 'code_digest' IS NOT NULL AS new,"
            " NOT EXISTS (SELECT 1 FROM events o WHERE o.run_id = e.run_id AND o.seq < e.seq AND o.type IN ('run.SUCCEEDED', 'run.FAILED', 'run.ROLLED_BACK')) AS first"
            " FROM events e JOIN runs r ON r.run_id = e.run_id LEFT JOIN step_attempts a ON a.attempt_id = e.payload ->> 'attempt'"
            " WHERE e.seq > ? AND (e.type LIKE 'run.%' AND e.type != 'run.acquired' AND e.type != 'run.steer' OR e.type IN ('attempt.FAILED_CLEAN', 'attempt.FAILED_DIRTY'))"
            " ORDER BY e.seq LIMIT ?", after, limit)

    def active(self) -> list[Row]:
        """For each workflow: the runs that did not end, and the last event of the run that is quiet for the longest time."""
        return self._rows(
            "SELECT workflow, state, count(*) AS count, min(last) AS last FROM (SELECT workflow_id AS workflow, state,"
            " (SELECT max(at) FROM events e WHERE e.run_id = r.run_id) AS last FROM runs r WHERE state IN ('RUNNING', 'WAITING_APPROVAL', 'NEEDS_OPERATOR')) AS open"
            " GROUP BY workflow, state ORDER BY workflow, state")

    def last_event(self) -> int:
        rows = self._rows("SELECT coalesce(max(seq), 0) AS seq FROM events")
        return int(rows[0]["seq"]) if rows else 0

    def events(self, after: int) -> list[dict[str, Any]]:
        rows = self._rows("SELECT seq, run_id, type, payload, at FROM events WHERE seq > ? ORDER BY seq LIMIT 500", after)
        return [row | {"payload": json.loads(row["payload"])} for row in rows]

    # Commands.

    def _spawn(self, *args: str, stdin: str | None = None) -> Child:
        with self._lock:
            if self._closed or len(self._children) >= MAX_CHILDREN:
                raise Busy
            name = ACTOR.get()
            child = Child([*self._cli, *args, *(["--as", name] if name and args[0] not in ("check", "init", "rearm") else [])], self.root, stdin)
            self._children.add(child)

        def work() -> None:
            child.wait()
            with self._lock:
                self._children.discard(child)

        threading.Thread(target=work).start()
        return child

    def command(self, *args: str, stdin: str | None = None) -> Child:
        """Run a short command to its end."""
        child = self._spawn(*args, stdin=stdin)
        if not child.done.wait(COMMAND_S):
            child.stop(force=True)
            child.done.wait()
        return child

    def plan(self, path: object) -> dict[str, Any]:
        child = self.command("check", str(self.workflow(path)), "--json")
        if plan := _object(child.out):
            return plan | {"summary": words.summary(plan)}
        raise Rejected(_reason(child.err))

    def create(self, name: object, template: object) -> dict[str, Any]:
        """A new folder with the files of a template. It runs nothing, and the version is not accepted."""
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name, re.A) or len(name) > 64:
            raise Rejected("the name needs lowercase letters, digits, and single - characters")
        if not isinstance(template, str) or template not in docs.templates():
            raise LookupError(f"no such template. Available: {', '.join(docs.templates())}")
        return {"path": f"{name}/workflow.py"} | self.act("init", name, "--template", template)

    def act(self, *args: str, stdin: str | None = None) -> dict[str, Any]:
        child = self.command(*args, stdin=stdin)
        if child.code:
            raise Rejected(_reason(child.err))
        return {"message": child.out.strip()}

    def _ended(self, child: Child, path: Path) -> dict[str, Any] | None:
        """The result of a child that stopped. None if it still works."""
        if not child.done.is_set():
            return None
        if child.code == NOT_ACCEPTED:
            return {"run_id": None, "state": "NOT_ACCEPTED", "command": f"unop check {shlex.quote(str(path))} --accept", "directory": str(self.root)}
        result = _object(child.out)
        if "state" in result:
            return {"run_id": result.get("run_id"), "state": result["state"]}
        return {"run_id": None, "state": "REFUSED", "error": _reason(child.err)}

    def _new_run(self, child: Child, path: Path, after: int, parent: str | None, values: Mapping[str, Any], run_id: str | None = None) -> dict[str, Any]:
        """Wait for the journal row of the run that the child created.

        shortcut: without a run_id (a fork), if a terminal does the same at the same time, the two run IDs can be exchanged.
        """
        deadline = time.monotonic() + START_S
        while time.monotonic() < deadline:
            if ended := self._ended(child, path):
                return ended
            rows = self._rows("SELECT run_id, state, input FROM runs WHERE rowid > ? AND workflow_path = ? AND parent_run_id IS ?"
                              " AND (? IS NULL OR run_id = ?) ORDER BY rowid", after, str(path), parent, run_id, run_id)
            for row in rows:
                if (json.loads(row["input"]) or {}).get("vars", {}) == values:
                    with self._lock:
                        if row["run_id"] in self._claimed:
                            continue
                        self._claimed.add(row["run_id"])
                    return {"run_id": row["run_id"], "state": row["state"]}
            child.done.wait(0.05)
        return {"run_id": None, "state": "STARTING"}

    def _last_run(self) -> int:
        rows = self._rows("SELECT coalesce(max(rowid), 0) AS last FROM runs")
        return int(rows[0]["last"]) if rows else 0

    def start(self, path: object, values: Mapping[str, Any]) -> dict[str, Any]:
        file, after, run_id = self.workflow(path), self._last_run(), runtime.new_run_id()
        child = self._spawn("run", str(file), "--json", "--run-id", run_id, "--vars", "-", stdin=json.dumps(values))
        return self._new_run(child, file, after, None, values, run_id)

    def dry_run(self, path: object, values: Mapping[str, Any], fixtures: Mapping[str, Any]) -> dict[str, Any]:
        """Do a complete run that sends nothing, with a temporary journal. Return the result of 'unop run --dry-run --json'."""
        file = self.workflow(path)
        with tempfile.NamedTemporaryFile("w", prefix="unop-fixtures-", suffix=".json") as answers:
            json.dump(fixtures, answers)
            answers.flush()
            child = self.command("run", str(file), "--json", "--dry-run", "--fixtures", answers.name, "--vars", "-", stdin=json.dumps(values))
        ended = self._ended(child, file) or {}
        return ended if ended.get("run_id") is None else _object(child.out)

    def fork(self, run_id: str, step: str) -> dict[str, Any]:
        row = self._row(run_id)
        after = self._last_run()
        child = self._spawn("replay", run_id, "--mode", "fork", f"--from={step}", "--json")
        return self._new_run(child, Path(row["workflow_path"]), after, run_id, (json.loads(row["input"]) or {}).get("vars", {}))

    def replay(self, run_id: str) -> dict[str, Any]:
        """Check the saved result. This calls no model and no server."""
        if self._row(run_id)["state"] != "SUCCEEDED":
            raise Rejected("only a run that succeeded has a saved result")
        child = self.command("replay", run_id, "--json")
        if (result := _object(child.out)).get("result") in ("HIT", "STALE"):
            return {"run_id": run_id, "result": result["result"], "component": result.get("component")}
        raise Rejected(_reason(child.err))

    def _row(self, run_id: str) -> Row:
        rows = self._rows("SELECT * FROM runs WHERE run_id = ?", run_id)
        if not rows:
            raise LookupError(f"run {run_id} does not exist")
        return rows[0]

    def settle(self, run_id: str, calls: Mapping[str, Any]) -> dict[str, Any]:
        """Record what somebody saw in the target system, for calls with an unknown effect. Then resume the run."""
        if self._row(run_id)["state"] != "NEEDS_OPERATOR":
            raise Rejected("only a run in the state NEEDS_OPERATOR has calls to settle")
        rows = self._rows("SELECT c.call_id FROM tool_calls c JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ? AND c.state = 'UNKNOWN' AND c.risk = 'mutate'", run_id)
        unknown = {row["call_id"] for row in rows}
        if not calls or not calls.keys() <= unknown or not all(effect in ("applied", "failed") for effect in calls.values()):
            raise Rejected(f"calls must be an object with CALL_ID: applied or failed. Calls with an unknown effect: {', '.join(sorted(unknown)) or 'none'}")
        return self.proceed("resume", run_id, *(f"--settle={id}={effect}" for id, effect in calls.items()))

    def proceed(self, command: str, run_id: str, *options: str) -> dict[str, Any]:
        """Start 'resume' or 'rollback'. Return when it owns the run or stops."""
        row = self._row(run_id)
        deadline = time.monotonic() + START_S
        child = self._spawn(command, run_id, "--json", *options)
        while time.monotonic() < deadline:
            if ended := self._ended(child, Path(row["workflow_path"])):
                # A process that suspends the run can hold the lock for a short time after the state changed.
                if ended["state"] == "REFUSED" and "live owner" in ended["error"] and time.monotonic() < deadline - START_S + 3:
                    time.sleep(0.2)
                    child = self._spawn(command, run_id, "--json", *options)
                    continue
                return ended | {"run_id": run_id}
            now = self._row(run_id)
            # The epoch changes before the state. A rollback must not report the state from before it.
            started = now["state"] == "ROLLING_BACK" if command == "rollback" else now["state"] not in STOPPED
            if now["epoch"] != row["epoch"] and started:
                return {"run_id": run_id, "state": now["state"]}
            child.done.wait(0.05)
        return {"run_id": run_id, "state": self._row(run_id)["state"]}

    def kill(self, run_id: str) -> dict[str, Any]:
        """Stop a run. If no process owns it, 'resume' closes it: no new call can start."""
        state = self._row(run_id)["state"]
        result = {"run_id": run_id} | self.act("kill", run_id)
        return result | self.proceed("resume", run_id) if state in STOPPED else result

    def kill_all(self) -> dict[str, Any]:
        """Stop all runs and block new ones, also in a workspace that never had a run and thus has no journal."""
        if not storage.exists(self.root / ".runtime"):
            storage.journal(self.root / ".runtime").close()
        return self.act("kill", "--all")

    def decide(self, approval_id: str, grant: bool) -> dict[str, Any]:
        """Record the decision. After the last open decision, resume the run."""
        rows = self._rows("SELECT a.run_id FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a"
                          " USING (attempt_id) WHERE p.approval_id = ?", approval_id)
        if not rows:
            raise LookupError(f"approval {approval_id} does not exist")
        run_id = rows[0]["run_id"]
        self.act("approve", approval_id, *([] if grant else ["--deny"]))
        if self.run(run_id)["approvals"]:
            return {"run_id": run_id, "state": self._row(run_id)["state"]}
        return self.proceed("resume", run_id)

    def close(self) -> None:
        """Interrupt the children, as Ctrl-C does. A run that has no end stays resumable."""
        with self._lock:
            self._closed = True
            children = list(self._children)
        for child in children:
            child.stop(force=False)
        deadline = time.monotonic() + STOP_S
        for child in children:
            if not child.done.wait(max(0.0, deadline - time.monotonic())):
                child.stop(force=True)  # the journal keeps a crashed run resumable
                child.done.wait()
        self._reader.submit(lambda: self._journal.close() if self._journal else None).result()
        self._reader.shutdown()


class Workspaces:
    """The named workspaces of one program. Each one has its own journal, outputs, stop, and child processes."""

    def __init__(self, paths: Mapping[str, Path], default: str) -> None:
        roots: dict[Path, str] = {}
        for name, path in paths.items():
            if not NAME.fullmatch(name):
                raise ValueError(f"workspace {name!r}: use lowercase letters, digits, - and _")
            if not path.is_dir():
                raise ValueError(f"workspace {name}: {path} is not a directory")
            if other := roots.get(path.resolve()):
                raise ValueError(f"the workspaces {other} and {name} have the same directory")
            roots[path.resolve()] = name
        self.all = {name: Workspace(root) for root, name in roots.items()}
        self.default = default

    def __getitem__(self, name: str) -> Workspace:
        if name not in self.all:
            raise LookupError("no such workspace")
        return self.all[name]

    def split(self, path: str) -> tuple[Workspace, str]:
        """/api/workspaces/<name>/<rest> is /api/<rest> of that workspace. All other addresses are of the default workspace."""
        parts = path.split("/")
        if parts[1:3] == ["api", "workspaces"] and len(parts) > 4:
            return self[parts[3]], "/".join(["", "api", *parts[4:]])
        return self[self.default], path

    def describe(self) -> list[dict[str, Any]]:
        return [{"name": name, "default": name == self.default, "halted": item.halted()} for name, item in self.all.items()]

    def kill_all(self) -> tuple[bool, list[dict[str, Any]]]:
        """Stop each workspace. One that fails does not stop the others."""
        name = ACTOR.get()

        def work(item: Workspace) -> tuple[bool, str]:
            ACTOR.set(name)  # a pool thread has its own context
            try:
                return True, str(item.kill_all()["message"])
            except (Busy, OSError, Rejected, sqlite3.Error) as error:
                return False, str(error) or "too many active commands"

        with ThreadPoolExecutor(len(self.all)) as pool:
            results = list(pool.map(work, self.all.values()))
        return all(done for done, _ in results), [{"workspace": name, "stopped": done, "detail": text} for name, (done, text) in zip(self.all, results)]

    def close(self) -> None:
        with ThreadPoolExecutor(len(self.all)) as pool:  # the maximum time to stop is for each one
            list(pool.map(Workspace.close, self.all.values()))


def named(values: Sequence[str]) -> dict[str, Path]:
    """Read the options --workspace NAME=PATH."""
    found: dict[str, Path] = {}
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not path or name in found:
            raise ValueError(f"--workspace {value}: use NAME=PATH, one time for each name")
        found[name] = Path(path)
    return found


def choose(root: Path | None, paths: Mapping[str, Path]) -> Workspaces:
    """--root is the workspace 'default'. Without it, the first named workspace is the default, or this directory if there is none."""
    if root is None and paths:
        return Workspaces(paths, "default" if "default" in paths else next(iter(paths)))
    if "default" in paths:
        raise ValueError("--root is the workspace 'default'. Use a different name")
    return Workspaces({"default": root or Path(), **paths}, "default")
