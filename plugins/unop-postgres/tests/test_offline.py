"""Without a database: the SQL of the journal, the settings, and the worker with a queue in memory and the real command."""

import json
import re
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from unop import journal, runtime
from unop.contracts import Job, WorkQueue
from unop_postgres import Postgres, Record, _plain, translate
from unop_postgres.worker import Worker, main

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "flow"
# ///
import os, time
from pathlib import Path
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx) -> str:
    with open("starts", "a") as file:
        file.write(ctx.run_id + "\\n")
    if ctx.vars.get("wait"):
        while not Path("go").exists():
            time.sleep(0.05)
    return ctx.vars["name"]
'''


def test_each_difference_of_the_dialects() -> None:
    assert translate("SELECT e.payload ->> 'a' FROM e WHERE type LIKE 'attempt.%' AND x IS ? LIMIT ?") == \
        "SELECT replace(e.payload, '\\u0000', '\\ufffd')::json ->> 'a' FROM e WHERE type LIKE 'attempt.%%' AND x IS NOT DISTINCT FROM %s LIMIT nullif(%s, -1)"
    assert translate("(? IS NULL OR a = ?)") == "(%s IS NULL OR a = %s)"
    assert [_plain(value) for value in (True, None, 2, "a\0b", b"\0")] == [1, None, 2, "a\ufffdb", b"\0"]
    row = Record({"a": 1, "b": 2})
    assert row[1] == row["b"] == 2 and dict(row) == {"a": 1, "b": 2}


def test_the_schema_has_each_column_of_the_core() -> None:
    import unop_postgres

    def tables(text: str) -> dict[str, set[str]]:
        text = text.replace("IF NOT EXISTS ", "")
        return {name: set(re.findall(r"(?:^|,)\s*([a-z]\w*) (?:TEXT|INTEGER|REAL|BLOB|BIGINT|BIGSERIAL|DOUBLE|BYTEA)", body)) - {"rowid"}
                for name, body in re.findall(r"CREATE TABLE (\w+) \((.*?)\);", text, re.S)}

    core, here = tables(journal.SCHEMA), tables(unop_postgres.SCHEMA)
    assert len(core) == 6 and all(here[name] == columns for name, columns in core.items())


@pytest.mark.parametrize("settings, message", [({"dsn_ref": "postgres://a:b@c/d"}, "dsn_ref"), ({"dsn_ref": "env://A", "schema": 'x"; DROP'}, "schema")])
def test_unsafe_settings_are_refused(settings: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Postgres(**settings)


def test_an_error_has_no_password_and_a_remote_host_needs_tls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DSN", "postgresql://u:top-secret-word@127.0.0.1:1/x")
    with pytest.raises(journal.sqlite3.OperationalError, match="no connection") as caught:
        Postgres("env://DSN").journal(tmp_path / ".runtime")
    assert "top-secret" not in str(caught.value) and caught.value.__cause__ is None
    monkeypatch.setenv("DSN", "not an address")
    with pytest.raises(journal.sqlite3.OperationalError, match="not an address"):
        Postgres("env://DSN").journal(tmp_path / ".runtime")
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr("unop_postgres.Connection", lambda dsn, schema: seen.append((dsn, schema)))
    for dsn in ("host=db.example dbname=x", "host=db.example sslmode=verify-full", "host=127.0.0.1 dbname=x", "host=/run/pg"):
        monkeypatch.setenv("DSN", dsn)
        Postgres("env://DSN")._connect(tmp_path / "My Team-1/.runtime")
    assert ["sslmode=require" in dsn for dsn, _ in seen] == [True, False, False, False]
    assert {schema for _, schema in seen} == {"unop_my_team_1"}


class Memory:
    """A queue in memory. The runs are in the SQLite journal of the directory."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.renewed = 0

    def put(self, run_id: str, workflow: str, vars: Any) -> None:
        self.rows[run_id] = {"job": (run_id, workflow, vars), "state": "READY", "claim": 0, "until": 0.0, "note": ""}

    def claim(self, worker: str, lease_s: float) -> Job | None:
        for run_id, row in self.rows.items():
            if row["state"] in ("READY", "LEASED") and row["until"] < time.monotonic():
                row |= {"state": "LEASED", "claim": row["claim"] + 1, "until": time.monotonic() + lease_s}
                store = journal.Journal(Path(".runtime"))
                try:
                    state = store.run(run_id)["state"]
                except LookupError:
                    state = None
                store.close()
                return Job(*row["job"], row["claim"], state)
        return None

    def _mine(self, job: Job) -> bool:
        return bool(self.rows[job.run_id]["claim"] == job.claim and self.rows[job.run_id]["state"] == "LEASED")

    def renew(self, job: Job, lease_s: float) -> bool:
        self.renewed += 1
        if mine := self._mine(job):
            self.rows[job.run_id]["until"] = time.monotonic() + lease_s
        return mine

    def finish(self, job: Job, state: Any, note: str = "") -> bool:
        if mine := self._mine(job):
            self.rows[job.run_id] |= {"state": state, "note": note, "until": 0.0}
        return mine

    def jobs(self, limit: int) -> Any:
        return list(self.rows.values())[:limit]


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from unop import manifest, policy

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    Path("flow.py").write_text(FLOW)
    found = manifest.load(Path("flow.py"))
    policy.accept(policy.Acceptance(found.workflow_path, found.manifest_digest, found.code_digest))
    return tmp_path / "work"


def finish(worker: Worker, condition: Callable[[], bool], seconds: float = 40) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timeout"
        worker.tick()
        time.sleep(0.02)


def test_jobs_run_one_time_and_a_refused_one_says_why(workspace: Path) -> None:
    queue = Memory()
    ids = [runtime.new_run_id() for _ in range(3)]
    for number, run_id in enumerate(ids[:2]):
        queue.put(run_id, "flow.py", {"name": f"n{number}"})
    Path("other.py").write_text(FLOW.replace('"flow"', '"other"'))
    queue.put(ids[2], "other.py", {})
    proof: WorkQueue = queue
    Worker(proof, 2, 30).run(once=True)
    assert [queue.rows[run_id]["state"] for run_id in ids] == ["DONE", "DONE", "REFUSED"]
    assert "accept" in queue.rows[ids[2]]["note"] and sorted(Path("starts").read_text().split()) == sorted(ids[:2])
    store = journal.Journal(Path(".runtime"))
    assert [json.loads(store.run(run_id)["output"] or "null") or store.run(run_id)["state"] for run_id in ids[:2]]
    store.close()


def test_a_dead_command_continues_with_resume(workspace: Path) -> None:
    queue, run_id = Memory(), runtime.new_run_id()
    queue.put(run_id, "flow.py", {"name": "a", "wait": True})
    worker = Worker(queue, 1, 3)
    finish(worker, Path("starts").exists)
    worker.active[run_id].child.kill()
    finish(worker, lambda: not worker.active)
    assert queue.rows[run_id]["state"] == "LEASED"  # nobody says that it is complete
    Path("go").touch()
    finish(worker, lambda: queue.rows[run_id]["state"] == "DONE")
    assert queue.rows[run_id]["claim"] == 2 and Path("starts").read_text().split() == [run_id] * 2


def test_a_lost_lease_stops_the_command_and_a_stop_gives_the_job_back(workspace: Path) -> None:
    queue, run_id = Memory(), runtime.new_run_id()
    queue.put(run_id, "flow.py", {"name": "a", "wait": True})
    worker = Worker(queue, 1, 3)
    finish(worker, Path("starts").exists)
    finish(worker, lambda: queue.renewed > 1)
    child = worker.active[run_id].child
    queue.rows[run_id] |= {"claim": 9, "until": time.monotonic() + 999}  # a different worker has it
    finish(worker, lambda: not worker.active)
    assert child.poll() is not None and queue.rows[run_id]["state"] == "LEASED"
    queue.rows[run_id] |= {"until": 0.0}
    Path("starts").unlink()
    thread = threading.Thread(target=worker.run)
    thread.start()
    while not Path("starts").exists():
        time.sleep(0.02)
    worker.stopped.set()
    thread.join(20)
    assert not thread.is_alive() and queue.rows[run_id]["state"] == "READY"


def test_the_command_needs_a_storage(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["add", "flow.py"]) == 1 and 'storage = "postgres"' in capsys.readouterr().err
    assert main(["add", "/etc/hosts"]) == 1 and "not a file of this workspace" in capsys.readouterr().err
    assert "unop_postgres" in sys.modules


@pytest.mark.parametrize("lease", ["nan", "inf", "1e300", "2"])
def test_a_wrong_lease_is_refused(lease: str, workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["start", "--lease", lease]) == 1 and "--lease 3 to 86400" in capsys.readouterr().err
