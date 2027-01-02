"""Each journal event has the hash of the event before it in the same run."""

import json
import sqlite3
from pathlib import Path

from unop.journal import Journal, event_hash


def _run(journal: Journal, run_id: str) -> None:
    journal.create_run(run_id, workflow_id="wf", code_digest="c", config_digest="x", manifest_digest="m", input={})
    journal.set_run(run_id, 1, "RUNNING", "SUCCEEDED", output=json.dumps({"n": 1.5}))


def _check(folder: Path, run_id: str) -> int:
    database = sqlite3.connect(folder / "journal.db")
    rows = database.execute("SELECT type, payload, at, prev_hash, row_hash FROM events WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
    database.close()
    previous = ""
    for type, payload, at, before, own in rows:
        assert before == previous and own == event_hash(previous, run_id, type, payload, at)
        previous = own
    return len(rows)


def test_the_events_of_each_run_are_a_chain(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    _run(journal, "a")
    _run(journal, "b")
    journal.close()
    assert _check(tmp_path, "a") == _check(tmp_path, "b") == 2


def test_a_journal_of_an_older_version_opens(tmp_path: Path) -> None:
    database = sqlite3.connect(tmp_path / "journal.db")
    database.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, type TEXT NOT NULL,"
                     " payload TEXT NOT NULL, at REAL NOT NULL)")
    database.execute("INSERT INTO events (run_id, type, payload, at) VALUES ('old', 'run.RUNNING', '{}', 1.0)")
    database.commit()
    database.close()
    for _ in range(2):
        journal = Journal(tmp_path)
        journal.close()
    journal = Journal(tmp_path)
    _run(journal, "new")
    journal.close()
    assert _check(tmp_path, "new") == 2
