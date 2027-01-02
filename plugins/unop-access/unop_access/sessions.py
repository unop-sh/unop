"""access:sessions: sign-ins that end at once. One row for each laptop (remote_cli) and each browser. The file has no token, only its SHA-256."""

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple

type Kind = Literal["remote_cli", "browser"]

PREFIX = "unop_lease_"  # a scanner for leaked secrets can find it
SEEN_S = 15  # write last_seen_at again after this time only: a read must not wait for a write
KEEP_S = 30 * 86400  # an ended session stays in the list for this time. Its audit rows stay
TABLES = """
CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, user TEXT NOT NULL, roles TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
  token_sha256 TEXT NOT NULL UNIQUE, basis TEXT NOT NULL, parent TEXT, issued_at REAL NOT NULL, expires_at REAL NOT NULL, last_seen_at REAL NOT NULL,
  revoked_at REAL, revoked_by TEXT);
CREATE TABLE IF NOT EXISTS audit (at REAL NOT NULL, who TEXT NOT NULL, action TEXT NOT NULL, session_id TEXT NOT NULL, user TEXT NOT NULL, label TEXT NOT NULL);
"""


class Session(NamedTuple):
    session_id: str
    user: str
    roles: tuple[str, ...]
    label: str
    kind: Kind
    basis: str  # the server compares it: a changed credential ends the session
    issued_at: float
    expires_at: float
    last_seen_at: float
    revoked_at: float | None
    revoked_by: str | None


FIELDS = ", ".join(Session._fields)


def digest(token: str) -> str:
    return hashlib.sha256(token.encode(errors="replace")).hexdigest()


def _session(row: Sequence[Any]) -> Session:
    found = Session(*row)
    return found._replace(roles=tuple(json.loads(str(found.roles))))


class Sessions:
    def __init__(self, path: Path) -> None:
        with contextlib.suppress(FileExistsError):
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        if path.stat().st_mode & 0o077:
            raise PermissionError(f"other users can read {path}. Use chmod 600")
        # isolation_level None: each statement is its own transaction. Several servers can use one file.
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.execute("PRAGMA busy_timeout = 10000")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")  # a revocation survives a power loss
        self._db.executescript(TABLES)
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _write(self) -> Any:
        """A change and its audit rows are one transaction."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def mint(self, user: str, roles: Sequence[str], *, label: str, kind: Kind, seconds: float, basis: str, parent: Session | None = None) -> tuple[str, Session]:
        """Return the token one time. A session that comes from a different one ends with it, and not later."""
        token, now = PREFIX + secrets.token_urlsafe(32), time.time()
        end = min(now + seconds, parent.expires_at) if parent else now + seconds
        session = Session(f"sess-{secrets.token_hex(8)}", user, tuple(roles), label, kind, basis, now, end, now, None, None)
        with self._write() as db:
            db.execute("DELETE FROM sessions WHERE min(expires_at, coalesce(revoked_at, expires_at)) < ?", (now - KEEP_S,))
            if parent and not db.execute("SELECT 1 FROM sessions WHERE session_id = ? AND revoked_at IS NULL", (parent.session_id,)).fetchone():
                raise LookupError("the session of this request has ended")
            db.execute(f"INSERT INTO sessions ({FIELDS}, token_sha256, parent) VALUES ({', '.join('?' * (len(Session._fields) + 2))})",
                       (*session._replace(roles=json.dumps(roles)), digest(token), parent.session_id if parent else None))  # type: ignore[arg-type]
            db.execute("INSERT INTO audit VALUES (?, ?, 'mint', ?, ?, ?)", (now, user, session.session_id, user, label))
        return token, session

    def find(self, token: str, kind: Kind) -> Session | None:
        """The live session of a token. It reads the file each time, thus a revocation by a different process is effective at once."""
        wanted, now = digest(token), time.time()
        with self._lock:
            row = self._db.execute(f"SELECT token_sha256, {FIELDS} FROM sessions WHERE token_sha256 = ?", (wanted,)).fetchone()
            if row is None or not hmac.compare_digest(row[0], wanted):
                return None
            session = _session(row[1:])
            if session.revoked_at is not None or session.expires_at <= now or session.kind != kind:
                return None
            if now - session.last_seen_at > SEEN_S:
                self._db.execute("UPDATE sessions SET last_seen_at = ? WHERE session_id = ?", (now, session.session_id))
        return session

    def listing(self, user: str | None = None) -> list[Session]:
        """Newest first. Without a user: the sessions of all."""
        with self._lock:
            rows = self._db.execute(f"SELECT {FIELDS} FROM sessions WHERE ? IS NULL OR user = ? ORDER BY issued_at DESC", (user, user)).fetchall()
        return [_session(row) for row in rows]

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            row = self._db.execute(f"SELECT {FIELDS} FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return _session(row) if row else None

    def revoke(self, by: str, *, session_id: str | None = None, user: str | None = None) -> int:
        """End one session and those that came from it, all of one user, or without both: all. Return the number that were live."""
        now = time.time()
        with self._write() as db:
            rows = db.execute("UPDATE sessions SET revoked_at = ?, revoked_by = ? WHERE revoked_at IS NULL AND expires_at > ? AND (? IS NULL OR session_id = ? OR parent = ?)"
                              " AND (? IS NULL OR user = ?) RETURNING session_id, user, label", (now, by, now, session_id, session_id, session_id, user, user)).fetchall()
            db.executemany("INSERT INTO audit VALUES (?, ?, 'revoke', ?, ?, ?)", [(now, by, *row) for row in rows])
        return len(rows)

    def audit(self) -> list[tuple[Any, ...]]:
        """(at, who, action, session_id, user, label), oldest first."""
        with self._lock:
            return self._db.execute("SELECT * FROM audit ORDER BY rowid").fetchall()

    def close(self) -> None:
        with self._lock:
            self._db.close()
