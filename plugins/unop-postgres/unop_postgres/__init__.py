"""storage:postgres: the journal of unop in Postgres, for workers on several computers.

PostgresJournal is unop.journal.Journal with a different connection. Thus each rule and each state change is the same code.
"""

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from unop.contracts import Job, JobState, Json
from unop.defaults.secrets import LocalSecretProvider
from unop.journal import ADDED, Journal, Row, RunLocked
from unop.storage import StorageError

LOCAL = ("localhost", "127.0.0.1", "::1")
MAX_CRASHES = 5  # a job that stops its worker this many times is not given again
AGAIN_S = 5

TYPES = {"REAL": "DOUBLE PRECISION", "INTEGER": "BIGINT", "TEXT": "TEXT"}  # of SQLite

# The tables of unop.journal.SCHEMA. rowid is a column here: SQLite has it in each table.
SCHEMA = """
CREATE TABLE runs (
  rowid BIGSERIAL UNIQUE, run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, workflow_path TEXT NOT NULL,
  parent_run_id TEXT REFERENCES runs, state TEXT NOT NULL, control TEXT NOT NULL DEFAULT 'none',
  epoch BIGINT NOT NULL, code_digest TEXT NOT NULL, config_digest TEXT NOT NULL, manifest_digest TEXT NOT NULL,
  input TEXT, output TEXT, created_at DOUBLE PRECISION NOT NULL);
CREATE TABLE step_attempts (
  rowid BIGSERIAL UNIQUE, attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, step_id TEXT NOT NULL, step_key TEXT NOT NULL,
  attempt_no INTEGER NOT NULL, state TEXT NOT NULL, fingerprint TEXT, trace TEXT, output TEXT, error TEXT,
  pinned_from TEXT, continuation BYTEA, continuation_digest TEXT, adapter_version TEXT,
  UNIQUE (run_id, step_key, attempt_no));
CREATE INDEX attempts_by_key ON step_attempts (step_key);
CREATE TABLE tool_calls (
  rowid BIGSERIAL UNIQUE, call_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES step_attempts, ordinal INTEGER NOT NULL,
  generation INTEGER NOT NULL, state TEXT NOT NULL, risk TEXT NOT NULL, request TEXT NOT NULL,
  request_digest TEXT NOT NULL, external_key TEXT NOT NULL, response TEXT, undo_handler TEXT, undo_data TEXT,
  irreversible INTEGER NOT NULL DEFAULT 0, applied_seq BIGINT, UNIQUE (attempt_id, ordinal, generation));
CREATE TABLE approvals (
  rowid BIGSERIAL UNIQUE, approval_id TEXT PRIMARY KEY, call_id TEXT NOT NULL UNIQUE REFERENCES tool_calls, action_digest TEXT NOT NULL,
  state TEXT NOT NULL, actor TEXT, expires_at BIGINT NOT NULL);
CREATE TABLE steers (
  rowid BIGSERIAL UNIQUE, steer_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, message TEXT NOT NULL, actor TEXT NOT NULL,
  consumed_by TEXT, created_at DOUBLE PRECISION NOT NULL);
CREATE INDEX steers_by_run ON steers (run_id);
CREATE TABLE events (
  seq BIGSERIAL PRIMARY KEY, run_id TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
  at DOUBLE PRECISION NOT NULL);
CREATE INDEX events_by_run ON events (run_id, seq);
CREATE FUNCTION append_only() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'append-only'; END $$;
CREATE TRIGGER events_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON events FOR EACH STATEMENT EXECUTE FUNCTION append_only();
CREATE TABLE workspace (one BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (one), halted BOOLEAN NOT NULL DEFAULT FALSE);
INSERT INTO workspace DEFAULT VALUES;
CREATE TABLE jobs (
  seq BIGSERIAL UNIQUE, run_id TEXT PRIMARY KEY, workflow TEXT NOT NULL, vars TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'READY',
  worker TEXT, claim BIGINT NOT NULL DEFAULT 0, crashes INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
  not_before TIMESTAMPTZ NOT NULL DEFAULT now(), created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX jobs_open ON jobs (seq) WHERE state IN ('READY', 'LEASED', 'WAITING');
"""

# Only the events of a run with a checkpoint can be deleted. See unop.journal.NO_DELETE.
LATER = """
CREATE TABLE checkpoints (run_id TEXT PRIMARY KEY, max_seq BIGINT NOT NULL, anchor_hash TEXT NOT NULL, archive TEXT, pruned_at DOUBLE PRECISION);
CREATE INDEX runs_by_parent ON runs (parent_run_id);
CREATE INDEX attempts_by_pin ON step_attempts (pinned_from) WHERE pinned_from IS NOT NULL;
CREATE FUNCTION only_pruned() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM checkpoints WHERE run_id = OLD.run_id AND pruned_at IS NOT NULL) THEN RAISE EXCEPTION 'append-only'; END IF;
  RETURN OLD; END $$;
DROP TRIGGER events_append_only ON events;
CREATE TRIGGER events_append_only BEFORE UPDATE OR TRUNCATE ON events FOR EACH STATEMENT EXECUTE FUNCTION append_only();
CREATE TRIGGER events_only_pruned BEFORE DELETE ON events FOR EACH ROW EXECUTE FUNCTION only_pruned();
"""


class Record(dict[str, Any]):
    """A row that gives its values by name, or by position as sqlite3.Row does."""

    def __getitem__(self, key: Any) -> Any:
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def _records(cursor: Any) -> Callable[[Sequence[Any]], Record]:
    names = [column.name for column in cursor.description or ()]
    return lambda values: Record(zip(names, values))


def translate(text: str) -> str:
    """The SQL of the journal is SQLite. These are all its differences from Postgres."""
    text = text.replace("%", "%%").replace("unixepoch()", "extract(epoch FROM now())")
    # Postgres cannot read a JSON text with a NUL. The stored text stays, because the hash chain covers it.
    text = re.sub(r"\b((?:\w+\.)?payload) ->> ", r"replace(\1, '\\u0000', '\\ufffd')::json ->> ", text)
    text = re.sub(r"\bIS \?", "IS NOT DISTINCT FROM ?", text)
    text = re.sub(r"\bLIMIT \?", "LIMIT nullif(?, -1)", text)
    return text.replace("?", "%s")


def _plain(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    return value.replace("\0", "\ufffd") if isinstance(value, str) else value  # Postgres has no text with NUL


class Connection:
    """The part of sqlite3.Connection that the journal and its readers use."""

    def __init__(self, dsn: str, schema: str) -> None:
        self._dsn, self._schema = dsn, schema
        self.keep = False  # True: this session holds the lock of a run, thus a new session must not replace it
        self._raw = self._open()

    def _open(self) -> Any:
        # ClientCursor sends a complete statement: the server cannot know the type of a parameter in "? IS NULL".
        # The server finds a dead worker with tcp_keepalives, and then releases its locks.
        raw: Any = psycopg.connect(self._dsn, autocommit=True, cursor_factory=psycopg.ClientCursor, row_factory=_records, connect_timeout=10,
                              application_name="unop")
        try:
            for setting in ("synchronous_commit TO on", "tcp_keepalives_idle TO 10", "tcp_keepalives_interval TO 5", "tcp_keepalives_count TO 3",
                            "client_encoding TO 'UTF8'", "standard_conforming_strings TO on", "default_transaction_isolation TO 'read committed'"):
                raw.execute(f"SET {setting}")
            raw.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self._schema)))
            if raw.execute("SELECT to_regclass('jobs') AS found").fetchone()["found"] is None:
                with raw.transaction():
                    raw.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"unop/{self._schema}",))
                    raw.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self._schema)))
                    if raw.execute("SELECT to_regclass('jobs') AS found").fetchone()["found"] is None:
                        raw.execute(SCHEMA)
            self._upgrade(raw)
        except BaseException:
            raw.close()
            raise
        return raw

    def _upgrade(self, raw: Any) -> None:
        """The tables and columns that a journal of an older version does not have."""
        if raw.execute("SELECT to_regclass('checkpoints') AS found").fetchone()["found"] is None:
            with raw.transaction():
                raw.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"unop/{self._schema}",))
                if raw.execute("SELECT to_regclass('checkpoints') AS found").fetchone()["found"] is None:
                    raw.execute(LATER)
        found = {(row["table_name"], row["column_name"]) for row in raw.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()")}
        for table, columns in ADDED.items():
            if missing := [f"ADD COLUMN IF NOT EXISTS {name} {TYPES[type]}" for name, type in columns.items() if (table, name) not in found]:
                raw.execute(f"ALTER TABLE {table} {', '.join(missing)}")

    def execute(self, text: str, args: Sequence[Any] = ()) -> Any:
        with _errors():
            if self._raw.closed and not self.keep:
                self._raw = self._open()
            return self._raw.execute(translate(text), [_plain(value) for value in args])

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with _errors():
            if self._raw.closed and not self.keep:
                self._raw = self._open()
            with self._raw.transaction():
                yield

    def close(self) -> None:
        self._raw.close()


@contextmanager
def _errors() -> Iterator[None]:
    """The complete text of an error can have a statement with its values. Only the first line of the server goes on."""
    try:
        yield
    except psycopg.Error as error:
        reason = error.diag.message_primary or ("no connection" if isinstance(error, psycopg.OperationalError) else "")
        raise StorageError(f"postgres: {type(error).__name__}: {reason}") from None


class PostgresJournal(Journal):
    connection: Any

    def __init__(self, directory: Path, connection: Connection) -> None:
        self._runs = directory / "runs"  # the cursors of the event sinks stay on this computer
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        self._runs.mkdir(exist_ok=True)
        self._held: set[str] = set()
        self.connection = connection

    @contextmanager
    def _write(self) -> Iterator[Any]:
        with self.connection.transaction():
            yield self.connection

    def close(self) -> None:
        self.connection.close()  # the end of the session releases the run locks

    def _hold(self, run_id: str) -> None:
        self.connection.execute("SELECT 1 FROM runs WHERE run_id = ? FOR UPDATE", (run_id,))

    def _take_run_lock(self, run_id: str) -> None:
        if run_id in self._held:
            return
        self.connection.keep = True
        if not self.connection.execute("SELECT pg_try_advisory_lock(hashtextextended(current_schema() || '/' || ?, 0))", (run_id,)).fetchone()[0]:
            self.connection.keep = bool(self._held)
            raise RunLocked(f"run {run_id} has a live owner: a different terminal or program runs it now. If it shows a question, answer it there")
        self._held.add(run_id)

    def _holds(self, run_id: str) -> bool:
        return run_id in self._held

    def _release_run(self, run_id: str) -> None:
        self.connection.execute("SELECT pg_advisory_unlock(hashtextextended(current_schema() || '/' || ?, 0))", (run_id,))
        self._held.discard(run_id)
        self.connection.keep = bool(self._held)

    def _pack(self, text: str) -> str:
        return text  # a blob would be a file of this computer. Postgres compresses a large text

    def unpack(self, row: Row) -> Row:
        return row

    def _delete_run(self, connection: Any, run_id: str) -> None:
        super()._delete_run(connection, run_id)
        connection.execute("DELETE FROM jobs WHERE run_id = ?", (run_id,))

    def clean_up(self, *, vacuum: bool = False) -> None:
        """VACUUM makes the space free for new rows. Postgres does it also without this command."""
        for table in ("events", "steers", "approvals", "tool_calls", "step_attempts", "runs", "jobs") if vacuum else ():
            self.connection.execute(f"VACUUM {table}")

    def used_bytes(self) -> int | None:
        return None  # a deleted row stays in the files of Postgres until a VACUUM, thus their size does not tell what is in use

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        with self.connection.transaction():
            self.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            yield

    def _set_halt(self, on: bool) -> None:
        self.connection.execute("UPDATE workspace SET halted = ? = 1", (on,))

    def _halted(self) -> bool:
        """In create_run, FOR SHARE makes 'kill --all' wait. Thus it also finds the new run."""
        return bool(self.connection.execute("SELECT halted FROM workspace FOR SHARE").fetchone()[0])


class PostgresQueue:
    """The jobs. not_before is the end of a lease, or the time when a job can be claimed again. All times are of the server."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def put(self, run_id: str, workflow: str, vars: Mapping[str, Json]) -> None:
        self._connection.execute("INSERT INTO jobs (run_id, workflow, vars) VALUES (?, ?, ?)", (run_id, workflow, json.dumps(dict(vars))))

    def claim(self, worker: str, lease_s: float) -> Job | None:
        """The oldest job that can start or continue. A job that waits for a person can continue after the last decision, or after the end of the approval."""
        row = self._connection.execute(
            "UPDATE jobs SET state = 'LEASED', worker = ?, claim = claim + 1, crashes = crashes + (state = 'LEASED')::int,"
            " not_before = clock_timestamp() + make_interval(secs => ?) WHERE run_id = ("
            "  SELECT j.run_id FROM jobs j LEFT JOIN runs r USING (run_id) WHERE j.not_before <= clock_timestamp() AND j.crashes < ?"
            "  AND NOT (SELECT halted FROM workspace) AND (j.state IN ('READY', 'LEASED') OR j.state = 'WAITING' AND r.state = 'WAITING_APPROVAL'"
            "   AND NOT EXISTS (SELECT 1 FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a USING (attempt_id)"
            "    WHERE a.run_id = j.run_id AND p.state = 'PENDING' AND p.expires_at > unixepoch() AND r.control != 'kill'))"
            "  ORDER BY j.seq LIMIT 1 FOR UPDATE OF j SKIP LOCKED)"
            " RETURNING run_id, workflow, vars, claim, (SELECT state FROM runs r WHERE r.run_id = jobs.run_id) AS run_state", (worker, lease_s, MAX_CRASHES)).fetchone()
        return Job(**(row | {"vars": json.loads(row["vars"])})) if row else None

    def renew(self, job: Job, lease_s: float) -> bool:
        return bool(self._connection.execute("UPDATE jobs SET not_before = clock_timestamp() + make_interval(secs => ?) WHERE run_id = ? AND claim = ? AND state = 'LEASED'",
                                             (lease_s, job.run_id, job.claim)).rowcount)

    def finish(self, job: Job, state: JobState, note: str = "") -> bool:
        return bool(self._connection.execute(
            "UPDATE jobs SET state = ?, note = ?, crashes = 0, not_before = clock_timestamp() + make_interval(secs => ?) WHERE run_id = ? AND claim = ? AND state = 'LEASED'",
            (state, note, AGAIN_S if state == "READY" else 0, job.run_id, job.claim)).rowcount)

    def jobs(self, limit: int) -> list[Mapping[str, Json]]:
        """The newest jobs. CRASHED: the job stopped its workers MAX_CRASHES times."""
        return [dict(row) for row in self._connection.execute(
            "SELECT j.run_id, j.workflow, CASE WHEN j.crashes >= ? THEN 'CRASHED' ELSE j.state END AS state, r.state AS run_state, j.worker, j.crashes, j.note"
            " FROM jobs j LEFT JOIN runs r USING (run_id) ORDER BY j.seq DESC LIMIT ?", (MAX_CRASHES, limit))]


class Postgres:
    def __init__(self, dsn_ref: str, schema: str = "") -> None:
        if not dsn_ref.startswith(("env://", "file://")):
            raise ValueError("dsn_ref must be env://NAME or file:///path. Do not write the address with its password")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}|", schema):
            raise ValueError("schema must have lowercase letters, digits, and _")
        self._ref, self._schema = dsn_ref, schema

    def _connect(self, directory: Path) -> Connection:
        name = self._schema or "unop_" + re.sub(r"[^a-z0-9]+", "_", directory.resolve().parent.name.lower())[:58]
        try:
            dsn = LocalSecretProvider().resolve(self._ref, origin="").strip()
            parts = conninfo_to_dict(dsn)
        except LookupError as error:
            raise StorageError(f"postgres: {error}") from None
        except psycopg.Error:
            raise StorageError(f"postgres: the value of {self._ref} is not an address of Postgres") from None
        hosts = str(parts.get("host") or parts.get("hostaddr") or "").split(",")
        if "sslmode" not in parts and any(host and host not in LOCAL and not host.startswith("/") for host in hosts):
            dsn = psycopg.conninfo.make_conninfo(dsn, sslmode="require")
        with _errors():
            return Connection(dsn, name)

    def journal(self, directory: Path) -> PostgresJournal:
        return PostgresJournal(directory, self._connect(directory))

    def queue(self, directory: Path) -> PostgresQueue:
        return PostgresQueue(self._connect(directory))
