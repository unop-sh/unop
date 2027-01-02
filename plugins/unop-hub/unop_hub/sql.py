"""Read-only SQL over one local journal. The page can use it only if the operator sets sql_root."""

import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

MAX_ROWS = 10_000
MAX_S = 30.0
MAX_LENGTH = 8 * 1024 * 1024  # bytes of one value or row
PERMITTED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


def _authorize(action: int, first: str | None, second: str | None, *_: Any) -> int:
    if action not in PERMITTED or (action == sqlite3.SQLITE_FUNCTION and (second or "").lower() == "load_extension"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def select(root: Path, statement: str, *, rows: int = MAX_ROWS, seconds: float = MAX_S) -> Iterator[dict[str, Any]]:
    """Yield the rows of one SELECT. The authorizer refuses all other statements, also ATTACH and PRAGMA."""
    path = (root / ".runtime/journal.db").resolve()
    if not path.is_file():
        raise sqlite3.OperationalError(f"no journal in {path.parent}")
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        connection.row_factory = sqlite3.Row
        deadline = time.monotonic() + seconds
        connection.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_LENGTH)
        connection.set_authorizer(_authorize)
        for count, row in enumerate(connection.execute(statement)):
            if count >= rows:
                raise sqlite3.OperationalError(f"more than {rows} rows. Use LIMIT")
            yield {key: value.hex() if isinstance(value, bytes) else value for key, value in dict(row).items()}
    finally:
        connection.close()
