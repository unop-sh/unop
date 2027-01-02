"""With a real database: UNOP_TEST_POSTGRES_DSN is its address. Each test has its own schema.

The crash tests of the core run here again, with this journal: SIGKILL at each transition, then recover.
"""

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[3] / "core/tests"))

import psycopg  # noqa: E402
from support import MockApi, Sandbox  # noqa: E402
from test_journal_sigkill import (  # noqa: E402, F401
    test_dispatched_is_committed_before_the_first_byte, test_retry_after_failed_uses_a_new_external_key,
    test_sigkill_then_recovery_applies_each_mutation_at_most_once, test_undo_survives_a_crash_after_applied)
from test_parallel_routes import (  # noqa: E402, F401
    test_a_crash_after_the_first_success_keeps_the_winner, test_rollback_in_descending_applied_seq)
from test_steer import (  # noqa: E402, F401
    log, test_a_directive_cannot_permit_a_tool_or_an_approval, test_a_hook_refuses_one_directive_and_the_run_continues)
from unop.journal import OwnershipLost, RunLocked  # noqa: E402
from unop.storage import StorageError  # noqa: E402
from unop.verify import check_journal  # noqa: E402
from unop_postgres import SCHEMA, Connection, Postgres, PostgresJournal, PostgresQueue  # noqa: E402

DSN = os.environ.get("UNOP_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="UNOP_TEST_POSTGRES_DSN is not set")
ONE = '@wf.step("create_one")\nasync def create_one(ctx):\n    return (await create(ctx, ctx.vars["name"])).body\n'
SLOW = ('import asyncio, pathlib\n@wf.step("first")\nasync def first(ctx):\n    await create(ctx, ctx.vars["name"] + "-1")\n'
        '@wf.step("second")\nasync def second(ctx):\n    pathlib.Path("at-" + ctx.vars["name"]).touch()\n'
        '    while not pathlib.Path("go").exists():\n        await asyncio.sleep(0.05)\n    await create(ctx, ctx.vars["name"] + "-2")\n')


class PostgresSandbox(Sandbox):
    """The sandbox of the core tests, with its journal in a new schema."""

    def __init__(self, root: Path, api: MockApi) -> None:
        super().__init__(root, api)
        self.schema = f"t_{secrets.token_hex(6)}"
        self.env |= {"UNOP_TEST_POSTGRES_DSN": DSN}
        self.reader = Connection(DSN, self.schema)
        self.workers: list[subprocess.Popen[Any]] = []
        self.policy.write_text("")
        self._select()

    def allow(self, *args: Any, **kwargs: Any) -> None:
        super().allow(*args, **kwargs)
        self._select()

    def _select(self) -> None:
        self.policy.write_text(f'storage = "postgres"\n{self.policy.read_text()}[plugins.postgres]\ndsn_ref = "env://UNOP_TEST_POSTGRES_DSN"\nschema = "{self.schema}"\n')

    def rows(self, sql: str, *args: Any) -> list[Any]:
        return self.reader.execute(sql, args).fetchall()  # type: ignore[no-any-return]

    def worker(self, *args: str) -> subprocess.Popen[Any]:
        self.workers.append(subprocess.Popen([sys.executable, "-m", "unop_postgres.worker", *args], cwd=self.work, env=self.env, start_new_session=True,
                                             stderr=(self.work / f"worker-{len(self.workers)}").open("w")))
        return self.workers[-1]

    def add(self, name: str) -> str:
        done = subprocess.run([sys.executable, "-m", "unop_postgres.worker", "add", "workflow.py", "--vars", json.dumps({"name": name})],
                              cwd=self.work, env=self.env, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def job(self, run_id: str) -> Any:
        return self.rows("SELECT * FROM jobs WHERE run_id = ?", run_id)[0]

    def close(self) -> None:
        for worker in self.workers:
            if worker.poll() is None:
                worker.send_signal(signal.SIGTERM)
                worker.wait(30)
        self.reader.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.reader.close()


@pytest.fixture
def api() -> Iterator[MockApi]:
    found = MockApi()
    yield found
    found.close()


@pytest.fixture
def sandbox(tmp_path: Path, api: MockApi) -> Iterator[PostgresSandbox]:
    found = PostgresSandbox(tmp_path, api)
    yield found
    found.close()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], PostgresJournal]]:
    schema, made = f"t_{secrets.token_hex(6)}", []
    monkeypatch.setenv("DSN", DSN)

    def make() -> PostgresJournal:
        made.append(Postgres("env://DSN", schema).journal(tmp_path / ".runtime"))
        return made[-1]

    yield make
    for item in made:
        item.close()
    last = Connection(DSN, schema)
    last.execute(f"DROP SCHEMA {schema} CASCADE")
    last.close()


def wait(condition: Callable[[], Any], seconds: float = 60) -> Any:
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "timeout"
        time.sleep(0.05)
    return value


def create(journal: PostgresJournal, run_id: str = "r1") -> int:
    return journal.create_run(run_id, workflow_id="w", code_digest="c", config_digest="c", manifest_digest="m")


# The journal.


def test_one_owner_and_a_lost_session_cannot_write(store: Callable[[], PostgresJournal]) -> None:
    first, second = store(), store()
    assert create(first) == 1
    with pytest.raises(RunLocked):
        second.acquire("r1")
    pid = first.connection.execute("SELECT pg_backend_pid()").fetchone()[0]
    second.connection.execute("SELECT pg_terminate_backend(?)", (pid,))
    epoch = wait(lambda: _try(second))
    assert epoch == 2
    with pytest.raises(StorageError):  # no new session behind the back of the owner
        first.set_run("r1", 1, "RUNNING", "SUCCEEDED")
    third = store()
    with pytest.raises(OwnershipLost):
        third.set_run("r1", 1, "RUNNING", "SUCCEEDED")
    second.set_run("r1", 2, "RUNNING", "SUCCEEDED", output='"\\u0000 100% ?"')
    assert third.run("r1")["state"] == "SUCCEEDED" and json.loads(third.run("r1")["output"]) == "\0 100% ?"


def _try(journal: PostgresJournal) -> int | None:
    try:
        return journal.acquire("r1")
    except RunLocked:
        return None


def test_parallel_writers_keep_the_hash_chain(store: Callable[[], PostgresJournal]) -> None:
    owner = store()
    create(owner)
    others, errors = [store() for _ in range(6)], []

    def work(journal: PostgresJournal) -> None:
        try:
            for number in range(20):
                journal.steer("r1", f"message {number} '; DROP TABLE events; --", "a")
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=work, args=(item,)) for item in others]
    for thread in threads:
        thread.start()
    for number in range(20):
        owner.set_attempt(f"a{number}", 1, None, "RUNNING", run_id="r1", step_id="s", step_key="k", attempt_no=number)
    for thread in threads:
        thread.join()
    assert not errors and len(check_journal(owner, "r1")) == 1 + 120 + 20
    for statement in ("UPDATE events SET type = 'x'", "DELETE FROM events", "TRUNCATE events"):
        with pytest.raises(StorageError, match="append-only"):
            owner.connection.execute(statement)


def test_kill_all_closes_the_workspace_for_each_computer(store: Callable[[], PostgresJournal]) -> None:
    from unop.journal import Halted

    first, second = store(), store()
    create(first)
    assert second.halt() == 1 and first.run("r1")["control"] == "kill"
    with pytest.raises(Halted):
        create(first, "r2")
    second.rearm()
    assert create(first, "r2") == 1


def test_a_reader_comes_back_after_a_lost_session(store: Callable[[], PostgresJournal]) -> None:
    reader, other = store(), store()
    create(other)
    pid = reader.connection.execute("SELECT pg_backend_pid()").fetchone()[0]
    other.connection.execute("SELECT pg_terminate_backend(?)", (pid,))
    time.sleep(0.3)
    with pytest.raises(StorageError):
        reader.run("r1")
    assert reader.run("r1")["state"] == "RUNNING"


# The queue.


def test_a_job_has_one_worker_at_a_time(store: Callable[[], PostgresJournal]) -> None:
    queues = [PostgresQueue(store().connection) for _ in range(8)]
    for number in range(80):
        queues[0].put(f"job-{number}", "w.py", {"n": number})
    found: list[str] = []

    def work(queue: PostgresQueue) -> None:
        while job := queue.claim("w", 60):
            found.append(job.run_id)

    threads = [threading.Thread(target=work, args=(queue,)) for queue in queues]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == len(set(found)) == 80


def test_a_claim_skips_a_locked_job(store: Callable[[], PostgresJournal]) -> None:
    other, mine = store().connection, store().connection
    queue = PostgresQueue(mine)
    queue.put("a", "w.py", {})
    queue.put("b", "w.py", {})
    mine.execute("SET statement_timeout TO 5000")  # without SKIP LOCKED, the claim waits for the other transaction
    with other.transaction():
        other.execute("SELECT 1 FROM jobs WHERE run_id = 'a' FOR UPDATE")
        job = queue.claim("w", 60)
        assert job and job.run_id == "b" and queue.claim("w", 60) is None
    job = queue.claim("w", 60)
    assert job and job.run_id == "a"


def test_a_job_is_free_only_after_the_end_of_its_lease(store: Callable[[], PostgresJournal]) -> None:
    connection = store().connection
    queue = PostgresQueue(connection)
    queue.put("j", "w.py", {})
    assert queue.claim("a", 3)
    [end] = connection.execute("SELECT not_before FROM jobs").fetchone().values()
    assert queue.claim("b", 60) is None
    job = wait(lambda: queue.claim("b", 60), 20)
    row = connection.execute("SELECT worker, not_before - make_interval(secs => 60) >= ? AS after_the_end FROM jobs", (end,)).fetchone()
    assert job.claim == 2 and row["worker"] == "b" and row["after_the_end"]


def test_an_old_claim_has_no_effect_and_a_job_that_always_crashes_stops(store: Callable[[], PostgresJournal]) -> None:
    queue = PostgresQueue(store().connection)
    queue.put("j", "w.py", {})
    old = queue.claim("a", 0)
    new = queue.claim("b", 60)
    assert old and new and new.claim == old.claim + 1 and queue.claim("c", 60) is None
    assert not queue.renew(old, 60) and not queue.finish(old, "DONE") and queue.renew(new, 0)
    while queue.claim("d", 0):
        pass
    assert queue.jobs(5)[0]["state"] == "CRASHED" and queue.jobs(5)[0]["crashes"] == 5


# The workers: real processes, real commands, a real HTTP server.


def test_several_workers_do_each_mutation_one_time(sandbox: PostgresSandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(ONE)
    names = [f"item-{number}" for number in range(24)]
    ids = [sandbox.add(name) for name in names]
    for _ in range(3):
        sandbox.worker("start", "--slots", "2", "--lease", "10")
    wait(lambda: all(row["state"] == "DONE" for row in sandbox.rows("SELECT state FROM jobs")), 180)
    assert Counter(sandbox.api.applied) == Counter(names) and len([hit for hit in sandbox.api.hits if hit.method == "POST"]) == 24
    assert {row["state"] for row in sandbox.rows("SELECT state FROM runs")} == {"SUCCEEDED"} and {row["run_id"] for row in sandbox.rows("SELECT run_id FROM runs")} == set(ids)
    assert len({row["worker"] for row in sandbox.rows("SELECT worker FROM jobs")}) == 3
    assert sandbox.cli("verify-log").code == 0


def test_a_different_worker_continues_the_runs_of_a_dead_worker(sandbox: PostgresSandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(SLOW)
    ids = [sandbox.add(name) for name in ("a", "b", "c")]
    first = sandbox.worker("start", "--slots", "3", "--lease", "3")
    wait(lambda: all((sandbox.work / f"at-{name}").exists() for name in ("a", "b", "c")))
    children = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=True).stdout.split("\n")
    pids = [int(line.split()[0]) for line in children if line.split()[1:] == [str(first.pid)]]
    for pid in [first.pid, *pids]:  # the computer lost its power
        os.kill(pid, signal.SIGKILL)
    assert len(pids) == 3
    first.wait()
    (sandbox.work / "go").touch()
    sandbox.worker("start", "--slots", "3", "--lease", "3")
    wait(lambda: all(sandbox.job(run_id)["state"] == "DONE" for run_id in ids), 90)
    assert Counter(sandbox.api.applied) == Counter(f"{name}-{number}" for name in "abc" for number in (1, 2))
    assert len([hit for hit in sandbox.api.hits if hit.method == "POST"]) == 6  # not repeated and then found by the server: never sent again
    assert all(sandbox.state(run_id) == "SUCCEEDED" and sandbox.job(run_id)["crashes"] == 0 and sandbox.job(run_id)["claim"] == 2 for run_id in ids)


def test_a_run_waits_for_a_person_and_a_worker_continues_it(sandbox: PostgresSandbox) -> None:
    sandbox.allow(post="ask")
    sandbox.write(ONE)
    run_id = sandbox.add("a")
    sandbox.worker("start", "--lease", "5")
    wait(lambda: sandbox.job(run_id)["state"] == "WAITING")
    time.sleep(1.5)
    assert sandbox.job(run_id)["claim"] == 1 and not sandbox.api.applied  # it does not ask again and again
    sandbox.decide_all()
    wait(lambda: sandbox.job(run_id)["state"] == "DONE")
    assert sandbox.api.applied == ["a"] and sandbox.state(run_id) == "SUCCEEDED"


def test_the_commands_read_this_journal(sandbox: PostgresSandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(ONE.replace('ctx.vars["name"]', '"a"'))
    run_id = sandbox.succeed()
    assert not sandbox.db.exists()
    assert run_id in sandbox.cli("runs").out and "APPLIED" in sandbox.cli("logs", run_id).out
    assert sandbox.cli("replay", run_id, "--json").json["result"] == "HIT"
    assert sandbox.cli("rollback", run_id, "--json").json["state"] == "ROLLED_BACK" and sandbox.api.deleted == ["a"]
    assert sandbox.cli("kill", "--all").code == 0 and sandbox.cli("run", "workflow.py").code == 1 and sandbox.cli("rearm").code == 0
    assert re.search(r"OK +" + run_id, sandbox.cli("verify-log").out)


def test_the_servers_and_plugins_read_this_journal(sandbox: PostgresSandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    from unop import storage
    from unop_daemon.workspace import Workspace
    from unop_otel import spans
    from unop_tui.cli import Reader, State

    sandbox.allow(post="ask")
    sandbox.write(ONE)
    for name, value in sandbox.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(sandbox.work)
    space = Workspace(sandbox.work)
    try:
        run_id = space.start("workflow.py", {"name": "a"})["run_id"]
        [item] = wait(space.approvals)
        assert space.run(run_id)["approvals"][0]["approval_id"] == item["approval_id"] and not space.halted()
        state = State(root=str(sandbox.work), fx="off")  # type: ignore[arg-type]
        state.selected = run_id
        Reader(sandbox.work).read(state)
        assert [row["run_id"] for row in state.runs] == [run_id] and state.pending
        space.decide(item["approval_id"], True)
        wait(lambda: space.run(run_id)["state"] == "SUCCEEDED")
        step = space.run(run_id)["steps"][0]
        assert step["calls"][0]["state"] == "APPLIED" and step["duration_s"] is not None and [row["run_id"] for row in space.runs(5)] == [run_id]
        last = space.last_event()
        assert last == space.events(last - 1)[0]["seq"] and space.run_events(run_id)
        journal = storage.journal(sandbox.work / ".runtime")
        assert len(spans(journal, run_id, last)) >= 3
        journal.close()
    finally:
        space.close()


def test_votes_waits_and_a_denial(store: Callable[[], PostgresJournal]) -> None:
    journal = store()
    journal.create_run("r", workflow_id="w", code_digest="c", config_digest="c", manifest_digest="m")
    journal.set_attempt("a", 1, None, "RUNNING", run_id="r", step_id="s", step_key="k", attempt_no=1)
    journal.set_call("c", 1, None, "PLANNED", attempt_id="a", ordinal=0, generation=0, risk="mutate", request="{}", request_digest="d", external_key="e")
    journal.set_call("c", 1, "PLANNED", "WAITING_APPROVAL", approval=("ap", "d", int(time.time()) + 60))
    assert journal.vote("ap", "terminal", True, "uid:1", "100% sure") and not journal.vote("ap", "terminal", True, "uid:2", "")
    assert [(vote["principal"], vote["evidence"]) for vote in journal.votes("r", "ap")] == [("uid:1", "100% sure")]
    journal.set_attempt("a", 1, "RUNNING", "SUSPENDED")
    journal.set_run("r", 1, "RUNNING", "WAITING_APPROVAL")
    assert (journal.recent(1)[0]["pending_approvals"], journal.recent(1)[0]["decision"]) == (1, None)
    time.sleep(0.3)
    assert journal.decide("ap", False, "uid:1") and journal.recent(1)[0]["decision"] == "DENIED"
    journal.set_run("r", 1, "WAITING_APPROVAL", "RUNNING")
    journal.set_attempt("a", 1, "SUSPENDED", "RUNNING")
    journal.set_call("c", 1, "WAITING_APPROVAL", "DENIED")
    journal.set_attempt("a", 1, "RUNNING", "FAILED_CLEAN")
    journal.set_run("r", 1, "RUNNING", "FAILED")
    for row in (journal.run("r"), journal.attempts("r")[0]):
        assert 300 <= row["wait_ms"] <= row["duration_ms"] == row["wait_ms"] + row["exec_ms"]
    journal.close()


def test_archive_and_prune(sandbox: PostgresSandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write('@wf.step("first")\nasync def first(ctx):\n    await create(ctx, "a")\n    return "x" * 200000\n')
    run = sandbox.succeed()
    [attempt] = sandbox.rows("SELECT started_at, ended_at, duration_ms, output FROM step_attempts")
    assert attempt["started_at"] <= attempt["ended_at"] and attempt["duration_ms"] >= 0 and len(attempt["output"]) > 200000
    with psycopg.connect(DSN, autocommit=True) as other:
        other.execute(f"SET search_path TO {sandbox.schema}")  # type: ignore[arg-type]
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            other.execute("DELETE FROM events")
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            other.execute("UPDATE events SET payload = '{}'")
    done = sandbox.cli("journal", "archive", "--before", "0s")
    assert done.code == 0, done
    [file] = (sandbox.work / ".runtime/archive").iterdir()
    assert file.name.endswith(".ndjson.gz")
    done = sandbox.cli("journal", "prune", "--before", "0s", "--vacuum")
    assert done.code == 0 and "1 runs deleted" in done.out, done
    assert not any(sandbox.rows(f"SELECT 1 FROM {table}") for table in ("runs", "step_attempts", "tool_calls", "events"))
    assert [row["run_id"] for row in sandbox.rows("SELECT run_id FROM checkpoints")] == [run]
    assert sandbox.cli("verify-log").code == 0


def test_a_schema_of_an_older_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schema = f"t_{secrets.token_hex(6)}"
    monkeypatch.setenv("DSN", DSN)
    old = SCHEMA.replace("at DOUBLE PRECISION NOT NULL);\nCREATE INDEX events_by_run", "at DOUBLE PRECISION NOT NULL, prev_hash TEXT, row_hash TEXT);\nCREATE INDEX events_by_run")
    assert old != SCHEMA
    with psycopg.connect(DSN, autocommit=True) as raw:
        raw.execute(f"CREATE SCHEMA {schema}")  # type: ignore[arg-type]
        raw.execute(f"SET search_path TO {schema}")  # type: ignore[arg-type]
        raw.execute(old)  # type: ignore[arg-type]
        try:
            journal = Postgres("env://DSN", schema).journal(tmp_path / ".runtime")
            create(journal, "r1")
            assert len(check_journal(journal, "r1")) == 1
            journal.close()
            found = {row[0] for row in raw.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s", (schema,))}
            assert {"duration_ms", "input_tokens", "reported_model", "anchor_hash"} <= found
        finally:
            raw.execute(f"DROP SCHEMA {schema} CASCADE")  # type: ignore[arg-type]


def test_a_nul_in_a_text_keeps_the_run_readable(store: Callable[[], PostgresJournal]) -> None:
    """Postgres cannot read \\u0000 from a JSON text. The stored text and the hash chain stay as they are."""
    journal = store()
    create(journal)
    journal.steer("r1", "a\0b", "ann")
    assert "a\0b" in [event.get("message") for event in journal.events("r1", 0)]
    journal.set_run("r1", journal.acquire("r1"), "RUNNING", "FAILED", error="a\0b")
    assert journal.reason("r1") == "a\ufffdb" and check_journal(journal, "r1")  # it raises for a wrong hash
