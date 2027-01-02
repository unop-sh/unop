"""SQLite WAL journal.

Each write method is one transaction plus one events row. The transaction holds .runtime/writer.lock.
All state changes go through these methods; the crash tests patch them.
"""

import ctypes
import json
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Any, Literal

from . import locks
from .blobs import PREFIX, Blobs
from .contracts import AttemptState, CallState, Json, RunState
from .manifest import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, workflow_path TEXT NOT NULL,
  parent_run_id TEXT REFERENCES runs, state TEXT NOT NULL, control TEXT NOT NULL DEFAULT 'none',
  epoch INTEGER NOT NULL, code_digest TEXT NOT NULL, config_digest TEXT NOT NULL, manifest_digest TEXT NOT NULL,
  input TEXT, output TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS step_attempts (
  attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, step_id TEXT NOT NULL, step_key TEXT NOT NULL,
  attempt_no INTEGER NOT NULL, state TEXT NOT NULL, fingerprint TEXT, trace TEXT, output TEXT, error TEXT,
  pinned_from TEXT, continuation BLOB, continuation_digest TEXT, adapter_version TEXT,
  UNIQUE (run_id, step_key, attempt_no));
CREATE INDEX IF NOT EXISTS attempts_by_key ON step_attempts (step_key);
CREATE TABLE IF NOT EXISTS tool_calls (
  call_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES step_attempts, ordinal INTEGER NOT NULL,
  generation INTEGER NOT NULL, state TEXT NOT NULL, risk TEXT NOT NULL, request TEXT NOT NULL,
  request_digest TEXT NOT NULL, external_key TEXT NOT NULL, response TEXT, undo_handler TEXT, undo_data TEXT,
  irreversible INTEGER NOT NULL DEFAULT 0, applied_seq INTEGER, UNIQUE (attempt_id, ordinal, generation));
CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY, call_id TEXT NOT NULL UNIQUE REFERENCES tool_calls, action_digest TEXT NOT NULL,
  state TEXT NOT NULL, actor TEXT, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS steers (
  steer_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, message TEXT NOT NULL, actor TEXT NOT NULL,
  consumed_by TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
  at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS events_by_run ON events (run_id, seq);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'append-only'); END;
"""
# Tables of a later version. checkpoints: the end of the event chain of a run that is in an archive, or that prune deleted.
LATER = """
CREATE TABLE IF NOT EXISTS checkpoints (
  run_id TEXT PRIMARY KEY, max_seq INTEGER NOT NULL, anchor_hash TEXT NOT NULL, archive TEXT, pruned_at REAL);
CREATE INDEX IF NOT EXISTS runs_by_parent ON runs (parent_run_id);
CREATE INDEX IF NOT EXISTS attempts_by_pin ON step_attempts (pinned_from) WHERE pinned_from IS NOT NULL;
"""
NO_DELETE = """
BEGIN;
DROP TRIGGER IF EXISTS events_no_delete;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
  WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE run_id = OLD.run_id AND pruned_at IS NOT NULL) BEGIN SELECT RAISE(ABORT, 'append-only'); END;
COMMIT;
"""
FINISHED = ("SUCCEEDED", "FAILED", "ROLLED_BACK")  # prune can delete these. After ROLLBACK_FAILED, a person must look
ABSENT = "run {} does not exist. 'unop runs' lists the runs of this directory"
PLACE = {"runs": ("workflow_id", "workflow_path", "config_digest"), "step_attempts": ("step_id", "step_key", "attempt_no", "pinned_from"), "tool_calls": ("ordinal", "generation")}
PAYLOADS = ("request", "response", "undo_data", "output")
# Columns that came after the first version. A new journal and an old one get them in the same way. NULL: not measured, or not ended.
TIMES = {"started_at": "REAL", "ended_at": "REAL", "duration_ms": "INTEGER", "wait_ms": "INTEGER", "exec_ms": "INTEGER"}
USAGE = {"input_tokens": "INTEGER", "output_tokens": "INTEGER", "reported_model": "TEXT"}
ADDED: dict[str, dict[str, str]] = {"runs": TIMES | USAGE, "step_attempts": TIMES | USAGE, "tool_calls": TIMES, "events": {"prev_hash": "TEXT", "row_hash": "TEXT"}}
ENDED = {"SUCCEEDED", "FAILED", "ROLLED_BACK", "ROLLBACK_FAILED", "FAILED_CLEAN", "FAILED_DIRTY", "APPLIED"}
WAITS = {"WAITING_APPROVAL", "SUSPENDED", "PAUSED", "NEEDS_OPERATOR", "ROLLBACK_FAILED"}  # a person or a resume is necessary
CHECKPOINT_WRITES = 1000
NETWORK_TYPES = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afs", "ceph", "glusterfs", "lustre", "9p", "fuse.sshfs"}
DRIVE_REMOTE = 4  # GetDriveTypeW

type Row = dict[str, Any]


class RunLocked(Exception):
    """A different owner holds .runtime/runs/<run_id>.lock."""


class OwnershipLost(Exception):
    """The epoch or the expected old state did not match."""


class UnsupportedFilesystem(Exception):
    """The journal directory is on a network filesystem."""


class AdmissionClosed(BaseException):
    """runs.control is 'kill' or 'pause'. No call can become DISPATCHED. BaseException: user code must not catch it."""


class Halted(Exception):
    """'unop kill --all' closed this workspace."""


def event_hash(previous: str, run_id: str, type: str, payload: str, at: float) -> str:
    return digest("event", [previous, run_id, type, json.loads(payload), at])


def _is_remote_drive(path: str) -> bool:
    """path is absolute. \\\\server\\share, \\\\?\\UNC\\server\\share, or a drive letter that points to a server."""
    if path.startswith("\\\\") and not re.match(r"\\\\[?.]\\[A-Za-z]:", path):
        return True
    root = re.sub(r"^\\\\[?.]\\", "", path)[:2] + "\\"
    return int(ctypes.windll.kernel32.GetDriveTypeW(root)) == DRIVE_REMOTE  # type: ignore[attr-defined, unused-ignore]


def is_network_filesystem(path: Path) -> bool:
    """Find the mount point of path. shortcut: other FUSE types are not detected on Linux."""
    if sys.platform == "win32":
        return _is_remote_drive(str(path.resolve()))
    if sys.platform == "darwin":
        listing = subprocess.run(["/sbin/mount"], capture_output=True, encoding="utf-8", check=True).stdout
        mounts = {m[1]: "local" not in m[2].split(", ") for m in re.finditer(r"(?m)^.* on (/.*) \((.*)\)$", listing)}
    else:
        entries = [line.split() for line in Path("/proc/self/mounts").read_text(encoding="utf-8").splitlines()]
        mounts = {entry[1].replace("\\040", " "): entry[2] in NETWORK_TYPES for entry in entries}
    parents = [str(parent) for parent in (path.resolve(), *path.resolve().parents)]
    return next((mounts[parent] for parent in parents if parent in mounts), False)


def effect_digest(call: Mapping[str, Any]) -> str:
    """What decides if and how a rollback undoes the call, and if a repeat is the same request for the server."""
    return digest("effect", [call["attempt_id"], call["risk"], call.get("undo_handler"), bool(call.get("irreversible")), call["external_key"]])


def place_digest(table: str, row: Mapping[str, Any]) -> str:
    """What says which file, step, or call a row belongs to. A resume and a rollback select their code with it."""
    return digest("place", [row.get(name) for name in PLACE[table]])


def _names(who: str) -> set[str]:
    """alice (uid:501) can be alice, and also uid:501."""
    return set(who.removesuffix(")").split(" ("))


class Journal:
    connection: sqlite3.Connection
    actor: str | None = None  # --as: the person for whom this process works

    def __init__(self, runtime_dir: Path, compression: str = "gzip") -> None:
        if is_network_filesystem(runtime_dir):
            raise UnsupportedFilesystem(f"{runtime_dir} is on a network filesystem")
        runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        runtime_dir.chmod(0o700)
        self._halt = runtime_dir / "HALT"
        self._runs = runtime_dir / "runs"
        self._runs.mkdir(exist_ok=True)
        self._writer = open(runtime_dir / "writer.lock", "a", encoding="utf-8")
        self._owned: dict[str, IO[str]] = {}
        self._writes = 0
        self._blobs = Blobs(runtime_dir / "blobs", compression)
        self.connection = sqlite3.connect(runtime_dir / "journal.db", isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        # SQLite must not checkpoint outside writer.lock, thus not when a connection closes.
        self.connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        with self._lock():
            for pragma in ("busy_timeout=5000", "journal_mode=WAL", "synchronous=FULL", "foreign_keys=ON",
                           "wal_autocheckpoint=0", *(["fullfsync=ON"] if sys.platform == "darwin" else [])):
                self.connection.execute(f"PRAGMA {pragma}")
            self.connection.executescript(SCHEMA)
            self.connection.executescript(LATER)
            trigger = self.connection.execute("SELECT sql FROM sqlite_master WHERE name = 'events_no_delete'").fetchone()
            if trigger is None or "checkpoints" not in trigger["sql"]:
                self.connection.executescript(NO_DELETE)
            for table, columns in ADDED.items():
                known = {row["name"] for row in self.connection.execute(f"PRAGMA table_info({table})")}
                for name in columns.keys() - known:
                    self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {columns[name]}")

    @contextmanager
    def _lock(self) -> Iterator[None]:
        locks.acquire(self._writer)
        try:
            yield
        finally:
            locks.release(self._writer)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock():
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
            except BaseException:
                self.connection.execute("ROLLBACK")
                raise
            self.connection.execute("COMMIT")
            self._writes += 1
            if self._writes % CHECKPOINT_WRITES == 0:
                self.connection.execute("PRAGMA wal_checkpoint(PASSIVE)")

    def close(self) -> None:
        """Checkpoint under writer.lock. Release the run locks."""
        with self._lock():
            self.connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
            self.connection.close()
        for lock in self._owned.values():
            lock.close()
        self._writer.close()

    def _event(self, run_id: str, type: str, **payload: Json) -> None:
        """Each event has the hash of the event before it in the same run. A change of an old event breaks the chain."""
        last = self.connection.execute("SELECT row_hash FROM events WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
        if self.actor and type.startswith(("run.", "control.")):
            payload.setdefault("actor", self.actor)
        previous, text, now = (last["row_hash"] if last else None) or "", json.dumps(payload), time.time()
        self.connection.execute("INSERT INTO events (run_id, type, payload, at, prev_hash, row_hash) VALUES (?, ?, ?, ?, ?, ?)",
                                (run_id, type, text, now, previous, event_hash(previous, run_id, type, text, now)))

    def _pack(self, text: str) -> str:
        return self._blobs.pack(text)

    def unpack(self, row: Row) -> Row:
        """Replace each reference to a blob with its text. A reader that does not use the methods of this class needs it."""
        return {name: self._blobs.unpack(value) if name in PAYLOADS and value else value for name, value in row.items()}

    def _hold(self, run_id: str) -> None:
        """No other transaction changes this run before the end of this one. Here writer.lock does that for all runs."""

    def _guard(self, run_id: str, epoch: int) -> str:
        """Check ownership in the current transaction. Return runs.control."""
        self._hold(run_id)
        row = self.connection.execute("SELECT control FROM runs WHERE run_id = ? AND epoch = ?", (run_id, epoch)).fetchone()
        if row is None:
            raise OwnershipLost(f"run {run_id}: epoch {epoch} is not current")
        return str(row["control"])

    def _change(self, table: str, key: str, id: str, old: str | None, new: str, cols: Row) -> None:
        """Insert the row (old=None), or compare and swap its state."""
        cols = {name: self._pack(value) if name in PAYLOADS and value else value for name, value in cols.items()} | {"state": new}
        if old is None:
            cols[key] = id
            sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
            self.connection.execute(sql, tuple(cols.values()))
            return
        sql = f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in cols)} WHERE {key} = ? AND state = ?"
        if self.connection.execute(sql, (*cols.values(), id, old)).rowcount != 1:
            raise OwnershipLost(f"{table} {id}: state is not {old}")

    def _waited(self, run_id: str, now: float, ids: set[str] | None) -> int:
        """The milliseconds in which one or more of these calls and attempts waited. None: the run, with all its parts. Parallel waits count one time."""
        kinds = "'call.WAITING_APPROVAL', 'attempt.SUSPENDED', 'run.PAUSED', 'run.NEEDS_OPERATOR', 'run.ROLLBACK_FAILED'"
        if self.connection.execute(f"SELECT 1 FROM events WHERE run_id = ? AND type IN ({kinds}) LIMIT 1", (run_id,)).fetchone() is None:
            return 0
        waiting: set[str] = set()
        total = since = 0.0
        for row in self.connection.execute("SELECT type, payload, at FROM events WHERE run_id = ? AND (type LIKE 'call.%' OR type LIKE 'attempt.%'"
                                           " OR type LIKE 'run.%') ORDER BY seq", (run_id,)).fetchall():
            kind, _, state = row["type"].partition(".")
            id = "run" if kind == "run" else json.loads(row["payload"])[kind]
            if ids is not None and id not in ids or not state.isupper():  # run.steer and run.acquired change no state
                continue
            before = bool(waiting)
            (waiting.add if state in WAITS else waiting.discard)(id)
            if waiting and not before:
                since = row["at"]
            elif before and not waiting:
                total += row["at"] - since
        return max(round((total + (now - since if waiting else 0)) * 1000), 0)

    def _times(self, table: str, key: str, id: str, new: str, *, start: bool, run_id: str, parts: set[str] | None) -> Row:
        """The columns of TIMES for a change of state. duration_ms is wall time: wait_ms, when a person had to decide or to resume, plus exec_ms.

        A call starts when it is sent. Thus its wait_ms is before its duration.
        """
        now = time.time()
        row = None if start else self.connection.execute(f"SELECT started_at FROM {table} WHERE {key} = ?", (id,)).fetchone()
        began = now if start else row["started_at"] if row else None
        times: Row = {"started_at": now} if start else {}
        if new in ENDED:
            duration = None if began is None else max(round((now - began) * 1000), 0)
            times |= {"ended_at": now, "duration_ms": duration, "exec_ms": duration}
            if table != "tool_calls" and duration is not None:
                waited = min(self._waited(run_id, now, parts), duration)
                times |= {"wait_ms": waited, "exec_ms": duration - waited}
        return times

    def _add_usage(self, table: str, key: str, id: str, usage: tuple[int | None, int | None, str]) -> None:
        """Add the tokens of one agent call. reported_model has each model one time, in the order of its first use."""
        row = self.connection.execute(f"SELECT input_tokens, output_tokens, reported_model FROM {table} WHERE {key} = ?", (id,)).fetchone()
        tokens = [old if new is None else (old or 0) + new for old, new in zip((row["input_tokens"], row["output_tokens"]), usage[:2])]
        models = dict.fromkeys(filter(None, [*(row["reported_model"] or "").split(", "), usage[2]]))
        self.connection.execute(f"UPDATE {table} SET input_tokens = ?, output_tokens = ?, reported_model = ? WHERE {key} = ?",
                                (*tokens, ", ".join(models) or None, id))

    def _take_run_lock(self, run_id: str) -> None:
        if run_id in self._owned:
            return
        lock = open(self._runs / f"{run_id}.lock", "a", encoding="utf-8")
        if not locks.acquire(lock, wait=False):
            lock.close()
            raise RunLocked(f"run {run_id} has a live owner: a different terminal or program runs it now. If it shows a question, answer it there")
        self._owned[run_id] = lock

    def create_run(self, run_id: str, *, workflow_id: str, code_digest: str, config_digest: str,
                   manifest_digest: str, input: Json = None, parent_run_id: str | None = None,
                   workflow_path: str = "") -> int:
        """Insert the run as RUNNING, take the run lock, and return the epoch."""
        self._take_run_lock(run_id)
        now = time.time()
        with self._write() as connection:
            self.check_halt()
            if self.checkpoint(run_id, pruned=True):
                raise LookupError(f"the run ID {run_id} was used. Its run is not in the journal now. Use a different ID")
            if connection.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
                raise LookupError(f"the run ID {run_id} is in the journal. Use a different ID for a new run")
            connection.execute(
                "INSERT INTO runs (run_id, workflow_id, workflow_path, parent_run_id, state, epoch, code_digest,"
                " config_digest, manifest_digest, input, created_at, started_at) VALUES (?, ?, ?, ?, 'RUNNING', 1, ?, ?, ?, ?, ?, ?)",
                (run_id, workflow_id, workflow_path, parent_run_id, code_digest, config_digest, manifest_digest,
                 json.dumps(input), now, now))
            self._event(run_id, "run.RUNNING", parent=parent_run_id, code_digest=code_digest, manifest_digest=manifest_digest, input_digest=digest("input", input),
                        place_digest=place_digest("runs", {"workflow_id": workflow_id, "workflow_path": workflow_path, "config_digest": config_digest}))
        return 1

    def acquire(self, run_id: str) -> int:
        """Take the run lock, increment the epoch, and return it."""
        self.run(run_id)
        self._take_run_lock(run_id)
        with self._write() as connection:
            row = connection.execute("UPDATE runs SET epoch = epoch + 1 WHERE run_id = ? RETURNING epoch", (run_id,)).fetchone()
            if row is None:  # prune deleted it before this process got the lock
                raise LookupError(ABSENT.format(run_id))
            self._event(run_id, "run.acquired", epoch=row["epoch"])
        return int(row["epoch"])

    def set_run(self, run_id: str, epoch: int, old: RunState, new: RunState, *, error: str | None = None, **cols: Any) -> None:
        """error: the reason of the new state. Its event is the only place."""
        with self._write():
            self._guard(run_id, epoch)
            undone = old == "ROLLING_BACK" and self.run(run_id)["ended_at"] is not None  # a later rollback does not change the duration of the run
            self._change("runs", "run_id", run_id, old, new, cols | ({} if undone else self._times("runs", "run_id", run_id, new, start=False, run_id=run_id, parts=None)))
            proof = {"output_digest": digest("output", json.loads(cols["output"]))} if cols.get("output") else {}
            self._event(run_id, f"run.{new}", old=old, **proof, **({"error": error} if error else {}))

    def set_attempt(self, attempt_id: str, epoch: int, old: AttemptState | None, new: AttemptState, **cols: Any) -> None:
        """old=None inserts the row."""
        with self._write() as connection:
            run_id = cols.get("run_id") or connection.execute(
                "SELECT run_id FROM step_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()["run_id"]
            self._guard(run_id, epoch)
            parts = {attempt_id, *(row["call_id"] for row in connection.execute("SELECT call_id FROM tool_calls WHERE attempt_id = ?", (attempt_id,)))} if new in ENDED else None
            self._change("step_attempts", "attempt_id", attempt_id, old, new, cols | self._times(
                "step_attempts", "attempt_id", attempt_id, new, start=old is None, run_id=run_id, parts=parts))
            proof: dict[str, Json] = {"output_digest": digest("output", json.loads(cols["output"]))} if cols.get("output") else {}
            if old is None:
                proof["place_digest"] = place_digest("step_attempts", cols)
            if cols.get("trace"):
                proof["trace_digest"] = digest("trace", cols["trace"])
            if cols.get("continuation_digest"):
                proof["continuation_digest"] = cols["continuation_digest"]
            self._event(run_id, f"attempt.{new}", attempt=attempt_id, old=old, **proof)

    def set_call(self, call_id: str, epoch: int, old: CallState | None, new: CallState, *,
                 approval: tuple[str, str, int] | None = None, action_digest: str | None = None,
                 approval_state: str | None = None, undoing: bool = False, settled_by: str | None = None,
                 usage: tuple[int | None, int | None, str] | None = None, **cols: Any) -> None:
        """old=None inserts the row. A change to DISPATCHED also consumes the approval. A pause does not stop an undo.
        ctx.approve sends nothing: its call goes from WAITING_APPROVAL to APPLIED, and the same transaction consumes the approval.

        approval: insert (approval_id, action_digest, expires_at) as PENDING.
        usage: (input tokens, output tokens, model) of an agent call. The same transaction adds them to the attempt and the run.
        The time of a call starts when it is sent. A call with an unknown effect has no end.
        """
        with self._write() as connection:
            attempt = cols.get("attempt_id") or connection.execute(
                "SELECT attempt_id FROM tool_calls WHERE call_id = ?", (call_id,)).fetchone()["attempt_id"]
            run_id = connection.execute("SELECT run_id FROM step_attempts WHERE attempt_id = ?", (attempt,)).fetchone()["run_id"]
            control = self._guard(run_id, epoch)
            if new == "DISPATCHED" and (control == "kill" or (control == "pause" and not undoing)):
                raise AdmissionClosed(control)
            if new == "APPLIED" and old != "APPLIED":
                cols["applied_seq"] = connection.execute(
                    "SELECT coalesce(max(applied_seq), 0) + 1 FROM tool_calls JOIN step_attempts USING (attempt_id)"
                    " WHERE run_id = ?", (run_id,)).fetchone()[0]
            if new == "DISPATCHED" or (old in ("DISPATCHED", "UNKNOWN") and new in ("APPLIED", "FAILED") and not settled_by):
                cols |= self._times("tool_calls", "call_id", call_id, new, start=new == "DISPATCHED", run_id=run_id, parts=None)
            if new in ("DISPATCHED", "APPLIED") and old in ("PLANNED", "WAITING_APPROVAL"):
                cols["wait_ms"] = self._waited(run_id, time.time(), {call_id})
            self._change("tool_calls", "call_id", call_id, old, new, cols)
            if usage:
                self._add_usage("step_attempts", "attempt_id", attempt, usage)
                self._add_usage("runs", "run_id", run_id, usage)
            if approval:
                connection.execute("INSERT INTO approvals (approval_id, call_id, action_digest, state, expires_at)"
                                   " VALUES (?, ?, ?, 'PENDING', ?)", (approval[0], call_id, *approval[1:]))
            if old == "WAITING_APPROVAL" and new in ("DISPATCHED", "APPLIED") and connection.execute(
                    "UPDATE approvals SET state = 'CONSUMED' WHERE call_id = ? AND action_digest = ?"
                    " AND state = 'GRANTED' AND expires_at > ?", (call_id, action_digest, time.time())).rowcount != 1:
                raise OwnershipLost(f"call {call_id}: no valid approval for this action")
            if approval_state:
                connection.execute("UPDATE approvals SET state = ? WHERE call_id = ? AND state IN ('PENDING', 'GRANTED')",
                                   (approval_state, call_id))
            proof: dict[str, Json] = {"request_digest": cols["request_digest"], "effect_digest": effect_digest(cols), "place_digest": place_digest("tool_calls", cols)} if old is None else {}
            if approval:
                proof |= {"action_digest": approval[1], "expires_at": approval[2]}
            if cols.get("applied_seq"):
                proof["applied_seq"] = cols["applied_seq"]
            if cols.get("undo_data"):
                proof["undo_digest"] = digest("undo", json.loads(cols["undo_data"]))
            if settled_by:
                proof["settled_by"] = settled_by
            if cols.get("response"):
                proof["response_digest"] = digest("response", json.loads(cols["response"]))
            self._event(run_id, f"call.{new}", call=call_id, old=old, **proof)

    def decide(self, approval_id: str, granted: bool, actor: str) -> bool:
        """Non-owner write. Return False if the approval is not PENDING."""
        state = "GRANTED" if granted else "DENIED"
        with self._write() as connection:
            owner = connection.execute("SELECT run_id FROM step_attempts JOIN tool_calls USING (attempt_id) JOIN approvals USING (call_id)"
                                       " WHERE approval_id = ?", (approval_id,)).fetchone()
            if owner is None:
                return False
            self._hold(run_id := owner["run_id"])
            row = connection.execute(
                "UPDATE approvals SET state = ?, actor = ? WHERE approval_id = ? AND state = 'PENDING' AND expires_at > ?"
                " RETURNING action_digest", (state, actor, approval_id, time.time())).fetchone()
            if row is None:
                return False
            self._event(run_id, f"approval.{state}", approval=approval_id, actor=actor, action_digest=row["action_digest"])
        return True

    def vote(self, approval_id: str, gate: str, granted: bool, principal: str, evidence: str, known: Collection[str] | None = None) -> bool:
        """Non-owner write: the answer of one gate of an approval. Return False if the approval is not PENDING, or if the gate has an answer.

        known: the gates with a vote that the caller read. If a newer vote can be from the same person, return False: the caller must decide again.

        The event is the only record. Thus the hash chain covers it.
        """
        with self._write() as connection:
            row = connection.execute("SELECT run_id FROM step_attempts JOIN tool_calls USING (attempt_id) JOIN approvals USING (call_id)"
                                     " WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                return False
            self._hold(run_id := row["run_id"])
            row = connection.execute("SELECT action_digest FROM approvals WHERE approval_id = ? AND state = 'PENDING' AND expires_at > ?",
                                     (approval_id, time.time())).fetchone()
            votes = self.votes(run_id, approval_id)
            newer = [vote for vote in votes if known is not None and vote["gate"] not in known]
            if row is None or any(vote["gate"] == gate for vote in votes) or any(_names(vote["principal"]) & _names(principal) for vote in newer):
                return False
            self._event(run_id, "approval.vote", approval=approval_id, gate=gate, granted=granted, principal=principal, evidence=evidence,
                        action_digest=row["action_digest"])
        return True

    def votes(self, run_id: str, approval_id: str) -> list[Row]:
        """The answers of the gates of an approval, oldest first."""
        return [vote for row in self.connection.execute("SELECT payload FROM events WHERE run_id = ? AND type = 'approval.vote' ORDER BY seq", (run_id,))
                if (vote := json.loads(row["payload"]))["approval"] == approval_id]

    def set_control(self, run_id: str, control: Literal["none", "pause", "kill"]) -> None:
        """Non-owner write. A pause does not replace a kill."""
        with self._write() as connection:
            if connection.execute("UPDATE runs SET control = ? WHERE run_id = ? AND NOT (? = 'pause' AND control = 'kill')",
                                  (control, run_id, control)).rowcount != 1:
                raise LookupError(f"run {run_id} does not exist or is killed. 'unop runs' lists the runs of this directory")
            self._event(run_id, f"control.{control}")

    def clear_pause(self, run_id: str) -> None:
        with self._write() as connection:
            if connection.execute("UPDATE runs SET control = 'none' WHERE run_id = ? AND control = 'pause'", (run_id,)).rowcount:
                self._event(run_id, "control.none")

    def steer(self, run_id: str, message: str, actor: str) -> str:
        """Non-owner write. The message must be redacted. The next agent call of the run gets it. Return the steer ID."""
        steer_id = f"steer-{secrets.token_hex(8)}"
        with self._write() as connection:
            self._hold(run_id)
            run = connection.execute("SELECT state, control FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise LookupError(ABSENT.format(run_id))
            if run["control"] == "kill" or run["state"] not in ("RUNNING", "WAITING_APPROVAL", "PAUSED", "NEEDS_OPERATOR"):
                raise LookupError(f"run {run_id} makes no more agent calls: it is killed or {run['state']}")
            connection.execute("INSERT INTO steers (steer_id, run_id, message, actor, created_at) VALUES (?, ?, ?, ?, ?)",
                               (steer_id, run_id, message, actor, time.time()))
            self._event(run_id, "run.steer", steer=steer_id, actor=actor, message=message)
        return steer_id

    def take_steers(self, run_id: str, epoch: int, place: str, earlier: str | None = None) -> None:
        """Give the open directives, and those of the place 'earlier', to one agent call."""
        open_ = "run_id = ? AND (consumed_by IS NULL OR consumed_by = ?)"
        if not self._select(f"SELECT 1 FROM steers WHERE {open_}", run_id, earlier):
            return
        with self._write() as connection:
            self._guard(run_id, epoch)
            rows = connection.execute(f"UPDATE steers SET consumed_by = ? WHERE {open_} RETURNING steer_id",
                                      (place, run_id, earlier)).fetchall()
            self._event(run_id, "steer.received", steers=[row["steer_id"] for row in rows], place=place)

    def refuse_steer(self, run_id: str, epoch: int, steer_id: str) -> None:
        """A hook refused the directive. No agent call gets it."""
        with self._write() as connection:
            self._guard(run_id, epoch)
            connection.execute("UPDATE steers SET consumed_by = 'refused' WHERE steer_id = ?", (steer_id,))
            self._event(run_id, "steer.refused", steer=steer_id)

    def halt(self) -> int:
        """Non-owner write. Close each run that is not finished, and block new runs. Return the number of runs."""
        with self._write() as connection:
            self._set_halt(True)
            rows = connection.execute("UPDATE runs SET control = 'kill' WHERE state IN ('RUNNING', 'WAITING_APPROVAL',"
                                      " 'PAUSED', 'NEEDS_OPERATOR') RETURNING run_id").fetchall()
            for row in rows:
                self._event(row["run_id"], "control.kill")
        return len(rows)

    def rearm(self) -> None:
        with self._write():
            self._set_halt(False)

    # Retention. unop.retention decides which runs.

    def mark_archived(self, run_id: str, max_seq: int, anchor_hash: str, archive: str) -> None:
        with self._write() as connection:
            connection.execute("INSERT INTO checkpoints (run_id, max_seq, anchor_hash, archive) VALUES (?, ?, ?, ?) ON CONFLICT (run_id) DO UPDATE"
                               " SET max_seq = excluded.max_seq, anchor_hash = excluded.anchor_hash, archive = excluded.archive"
                               " WHERE checkpoints.pruned_at IS NULL", (run_id, max_seq, anchor_hash, archive))

    def prune_run(self, run_id: str, before: float | None = None, *, keep_failed: bool = False) -> list[str]:
        """Delete a finished run with its subflows, and keep the ends of their chains, in one transaction. Return the deleted run IDs.

        Return no ID if they must stay: a process owns one of them, one is not finished or has an event since 'before', or a different run uses an
        output of them. A subflow never goes alone: a rollback of its parent needs its calls.
        """
        tree = self._tree(run_id)
        taken: list[str] = []
        try:
            for row in tree:
                if not self._holds(row["run_id"]):
                    self._take_run_lock(row["run_id"])
                    taken.append(row["run_id"])
            with self._write() as connection:
                for row in tree:
                    self._hold(row["run_id"])
                if not tree or self._tree(run_id) != tree or tree[-1]["parent_run_id"] is not None or not all(
                        row["state"] in FINISHED and (row["state"] != "FAILED" or not keep_failed) and (before is None or (row["at"] or 0) < before) for row in tree):
                    return []
                ids = [row["run_id"] for row in tree]
                for id in ids:
                    users = connection.execute("SELECT p.run_id FROM step_attempts p JOIN step_attempts a ON p.pinned_from = a.attempt_id WHERE a.run_id = ?", (id,))
                    if any(row["run_id"] not in ids for row in users.fetchall()):
                        return []
                for row in tree:
                    connection.execute(  # an archive from before the last event does not have the complete run
                        "INSERT INTO checkpoints (run_id, max_seq, anchor_hash, pruned_at) VALUES (?, ?, ?, ?) ON CONFLICT (run_id) DO UPDATE SET"
                        " archive = CASE WHEN checkpoints.max_seq = excluded.max_seq THEN checkpoints.archive END, max_seq = excluded.max_seq,"
                        " anchor_hash = excluded.anchor_hash, pruned_at = excluded.pruned_at", (row["run_id"], row["seq"] or 0, row["hash"] or "", time.time()))
                    self._delete_run(connection, row["run_id"])
        except RunLocked:
            return []
        finally:
            for id in taken:
                self._release_run(id)
        for id in ids:
            for file in self._runs.glob(f"{id}.*"):
                with suppress(OSError):  # on Windows, a different process can have it open
                    file.unlink()
        return ids

    def _tree(self, run_id: str) -> list[Row]:
        """The run and its subflows with their last events. A subflow comes before its parent."""
        last = "(SELECT {} FROM events e WHERE e.run_id = r.run_id ORDER BY e.seq DESC LIMIT 1)"
        return self._select("WITH RECURSIVE tree (id) AS (SELECT run_id FROM runs WHERE run_id = ? UNION SELECT r.run_id FROM runs r JOIN tree ON r.parent_run_id = tree.id)"
                            f" SELECT r.run_id, r.state, r.parent_run_id, {last.format('e.seq')} AS seq, {last.format('e.row_hash')} AS hash, {last.format('e.at')} AS at"
                            " FROM runs r JOIN tree ON r.run_id = tree.id ORDER BY r.rowid DESC", run_id)

    def _delete_run(self, connection: Any, run_id: str) -> None:
        attempts = "attempt_id IN (SELECT attempt_id FROM step_attempts WHERE run_id = ?)"
        for part in (f"approvals WHERE call_id IN (SELECT call_id FROM tool_calls WHERE {attempts})", f"tool_calls WHERE {attempts}",
                     "step_attempts WHERE run_id = ?", "steers WHERE run_id = ?", "events WHERE run_id = ?", "runs WHERE run_id = ?"):
            connection.execute(f"DELETE FROM {part}", (run_id,))

    def _holds(self, run_id: str) -> bool:
        return run_id in self._owned

    def _release_run(self, run_id: str) -> None:
        if lock := self._owned.pop(run_id, None):
            lock.close()

    def clean_up(self, *, vacuum: bool = False) -> None:
        """Delete the blobs that no row names. vacuum: give the free pages of the database back to the disk."""
        with self._lock():
            self._blobs.keep({text for _, text in self._references()})
            if vacuum:
                self.connection.execute("VACUUM")
                self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _references(self) -> list[tuple[str, str]]:
        """Each run ID with a reference of the run."""
        calls = "tool_calls JOIN step_attempts USING (attempt_id)"
        return [tuple(row) for column, table in (("output", "runs"), ("output", "step_attempts"), ("request", calls), ("response", calls), ("undo_data", calls))
                for row in self.connection.execute(f"SELECT run_id, {column} FROM {table} WHERE substr({column}, 1, {len(PREFIX)}) = ?", (PREFIX,))]

    def blob_bytes(self) -> list[tuple[str, int]]:
        return [(run_id, self._blobs.size(text)) for run_id, text in self._references()]

    def used_bytes(self) -> int | None:
        """The size of the pages with data and of the blobs. None: the storage does not know it."""
        pages, free, size = (int(self.connection.execute(f"PRAGMA {name}").fetchone()[0]) for name in ("page_count", "freelist_count", "page_size"))
        return (pages - free) * size + self._blobs.size()

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """All reads show the same moment."""
        self.connection.execute("BEGIN")
        try:
            yield
        finally:
            self.connection.execute("COMMIT")

    def _set_halt(self, on: bool) -> None:
        if on:
            self._halt.touch()
        else:
            self._halt.unlink(missing_ok=True)

    def _halted(self) -> bool:
        return self._halt.exists()

    def check_halt(self) -> None:
        if self._halted():
            raise Halted("'unop kill --all' closed this workspace. 'unop rearm' opens it")

    # Reads.

    def _select(self, sql: str, *args: Any) -> list[Row]:
        return [self.unpack(dict(row)) for row in self.connection.execute(sql, args)]

    def run(self, run_id: str) -> Row:
        rows = self._select("SELECT * FROM runs WHERE run_id = ?", run_id)
        if not rows:
            pruned = self.checkpoint(run_id, pruned=True)
            raise LookupError(ABSENT.format(run_id) if not pruned else
                              f"run {run_id} was deleted by 'unop journal prune'. Its archive: {pruned['archive'] or 'none'}")
        return rows[0]

    def checkpoint(self, run_id: str, *, pruned: bool = False) -> Row | None:
        """The end of the chain of a run that is in an archive. pruned: only if it is no longer in the journal."""
        rows = self._select("SELECT * FROM checkpoints WHERE run_id = ?", run_id)
        return rows[0] if rows and (rows[0]["pruned_at"] is not None or not pruned) else None

    def attempts(self, run_id: str, step_key: str | None = None) -> list[Row]:
        return self._select("SELECT * FROM step_attempts WHERE run_id = ? AND (? IS NULL OR step_key = ?) ORDER BY rowid",
                            run_id, step_key, step_key)

    def finished_elsewhere(self, run_id: str, step_key: str, fingerprint: str) -> list[Row]:
        """Successful attempts of other runs with the same K and F. Attempts with undone calls are not valid."""
        return self._select(
            "SELECT a.* FROM step_attempts a WHERE step_key = ? AND fingerprint = ? AND run_id != ? AND state = 'SUCCEEDED'"
            " AND NOT EXISTS (SELECT 1 FROM tool_calls c WHERE c.attempt_id = coalesce(a.pinned_from, a.attempt_id)"
            " AND c.state IN ('UNDOING', 'UNDONE', 'UNDO_FAILED')) ORDER BY a.rowid DESC", step_key, fingerprint, run_id)

    def calls(self, attempt_id: str) -> list[Row]:
        return self._select("SELECT * FROM tool_calls WHERE attempt_id = ? ORDER BY ordinal, generation", attempt_id)

    def run_calls(self, run_id: str, states: Sequence[CallState]) -> list[Row]:
        """Calls in the given states, newest effect first."""
        marks = ", ".join("?" * len(states))
        return self._select(
            "SELECT c.*, a.step_id, a.step_key FROM tool_calls c JOIN step_attempts a USING (attempt_id)"
            f" WHERE a.run_id = ? AND c.state IN ({marks}) ORDER BY c.applied_seq DESC", run_id, *states)

    def generation(self, run_id: str, step_key: str, ordinal: int) -> int:
        """Count the FAILED and UNDONE calls of this ordinal. An UNKNOWN call does not change the count."""
        return int(self.connection.execute(
            "SELECT count(*) FROM tool_calls c JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ?"
            " AND a.step_key = ? AND c.ordinal = ? AND c.state IN ('FAILED', 'UNDONE')",
            (run_id, step_key, ordinal)).fetchone()[0])

    def steers(self, run_id: str, place: str | None = None) -> list[Row]:
        """The directives of a run, or those that one agent call got."""
        return self._select("SELECT * FROM steers WHERE run_id = ? AND (? IS NULL OR consumed_by = ?) ORDER BY rowid",
                            run_id, place, place)

    def approval(self, call_id: str) -> Row:
        return self._select("SELECT * FROM approvals WHERE call_id = ?", call_id)[0]

    def approved(self, call_id: str) -> bool:
        return bool(self._select("SELECT 1 FROM approvals WHERE call_id = ? AND state = 'CONSUMED'", call_id))

    def approval_action(self, approval_id: str) -> Row | None:
        """The approval, and the action that it is about."""
        rows = self._select("SELECT p.*, c.request, c.undo_handler, a.step_id, a.run_id FROM approvals p JOIN tool_calls c USING (call_id)"
                            " JOIN step_attempts a USING (attempt_id) WHERE p.approval_id = ?", approval_id)
        return rows[0] | {"request": json.loads(rows[0]["request"])} if rows else None

    def denied(self, run_id: str, step_key: str, ordinal: int, request_digest: str) -> bool:
        """True if an earlier attempt of the step made the same call and got a denial."""
        return bool(self._select("SELECT 1 FROM tool_calls c JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ? AND a.step_key = ?"
                                 " AND c.ordinal = ? AND c.request_digest = ? AND c.state = 'DENIED'", run_id, step_key, ordinal, request_digest))

    def recent(self, limit: int) -> list[Row]:
        """The newest runs, with the number of approvals that a person can grant now. decision: DENIED or GRANTED, if the run has it only after a resume."""
        return self._select(
            f"SELECT r.run_id, r.workflow_id, r.state, r.created_at, {', '.join(f'r.{name}' for name in TIMES | USAGE)}, (SELECT count(*) FROM approvals p JOIN tool_calls c USING (call_id)"
            " JOIN step_attempts a USING (attempt_id) WHERE a.run_id = r.run_id AND p.state = 'PENDING' AND p.expires_at > ?"
            " AND r.state IN ('RUNNING', 'WAITING_APPROVAL') AND r.control != 'kill') AS pending_approvals,"
            " (SELECT min(p.state) FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a USING (attempt_id) WHERE a.run_id = r.run_id"
            " AND r.state = 'WAITING_APPROVAL' AND c.state = 'WAITING_APPROVAL' AND p.state IN ('DENIED', 'GRANTED')) AS decision FROM runs r ORDER BY r.rowid DESC LIMIT ?",
            time.time(), limit)

    def reason(self, run_id: str) -> str | None:
        """Why the run has its state now. None: no reason, or a journal of an older version."""
        rows = self._select("SELECT e.payload ->> 'error' AS error FROM events e JOIN runs r USING (run_id) WHERE run_id = ? AND e.type = 'run.' || r.state"
                            " ORDER BY e.seq DESC LIMIT 1", run_id)
        return rows[0]["error"] if rows else None

    def events(self, run_id: str, after: int) -> list[Row]:
        """The events of a run in seq order, with the step, request, and approval that each event is about. All are redacted.

        The journal keeps one error for each attempt. Only an event after the failure has it.
        """
        rows = self._select(
            "SELECT e.seq, e.type, e.at, e.payload, r.workflow_id AS workflow, a.step_id AS step, c.request,"
            " CASE WHEN e.type LIKE 'attempt.%' AND e.type NOT IN ('attempt.RUNNING', 'attempt.SUSPENDED', 'attempt.SUCCEEDED')"
            " THEN a.error END AS error,"
            " p.approval_id AS approval FROM events e JOIN runs r USING (run_id)"
            " LEFT JOIN approvals p ON p.approval_id = e.payload ->> 'approval' OR p.call_id = e.payload ->> 'call'"
            " LEFT JOIN tool_calls c ON c.call_id = coalesce(e.payload ->> 'call', p.call_id)"
            " LEFT JOIN step_attempts a ON a.attempt_id = coalesce(e.payload ->> 'attempt', c.attempt_id)"
            " WHERE e.run_id = ? AND e.seq > ? ORDER BY e.seq", run_id, after)
        return [{"seq": row["seq"], "type": row["type"], "run_id": run_id, "request": json.loads(row["request"] or "null"), "error": row["error"],
                 **json.loads(row["payload"]), **{key: row[key] for key in ("workflow", "step", "approval", "at")}} for row in rows]

    def cursor(self, run_id: str, sink: str) -> Path:
        """The file that keeps the last seq that a sink got."""
        return self._runs / f"{run_id}.{sink}.seq"

    def pending_approvals(self, run_id: str) -> list[Row]:
        return self._select(
            "SELECT p.*, c.request, c.undo_handler, a.step_id FROM approvals p JOIN tool_calls c USING (call_id)"
            " JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ? AND p.state = 'PENDING' ORDER BY p.rowid", run_id)
