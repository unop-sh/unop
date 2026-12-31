"""V01_CONTRACT.md sections 3.2 and 3.5: SIGKILL at each transition, then recover."""

import sqlite3
import stat
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import NamedTuple, get_args

import pytest
from support import KILLED, Crash, Sandbox
from unop import contracts, journal, locks
from unop.journal import Journal

ONE = '@wf.step("create_one")\nasync def create_one(ctx):\n    return (await create(ctx, "a")).body\n'
TWO = ('@wf.step("create_two")\nasync def create_two(ctx):\n'
       '    for name in ("a", "b"):\n        await create(ctx, name)\n')
GATHER = ('import asyncio\n@wf.step("create_two")\nasync def create_two(ctx):\n'
          '    await asyncio.gather(create(ctx, "a"), create(ctx, "b"))\n')
PAUSE = ('@wf.step("create_one")\nasync def create_one(ctx):\n    import os, subprocess, sys\n'
         '    if not os.path.exists("paused"):\n        open("paused", "w").close()\n'
         '        subprocess.run([sys.executable, "-m", "unop.cli", "pause", ctx.run_id], check=True, stdout=sys.stderr)\n'
         '    return (await create(ctx, "a")).body\n')
OUTSIDE = '@wf.step("outside")\nasync def outside(ctx):\n    await ctx.request("api", "POST", "/admin", irreversible=True)\n'


class Case(NamedTuple):
    """setup commands run first. Then command runs with the crash. Then the run must converge."""

    name: str
    transitions: list[tuple[str, str | None, str]]
    final: set[str]
    body: str = ONE
    gate: str = "ask"
    script: tuple[str, ...] = ()
    setup: tuple[str, ...] = ()  # run, approve, deny, kill, undo_reject
    command: str = "run"


CASES = [
    Case("suspend", [("set_call", None, "PLANNED"), ("set_call", "PLANNED", "WAITING_APPROVAL"),
                     ("set_attempt", "RUNNING", "SUSPENDED"), ("set_run", "RUNNING", "WAITING_APPROVAL")], {"SUCCEEDED"}),
    Case("decide", [("decide", "PENDING", "GRANTED")], {"SUCCEEDED"}, setup=("run",), command="approve"),
    Case("resume", [("set_run", "WAITING_APPROVAL", "RUNNING"), ("set_call", "WAITING_APPROVAL", "DISPATCHED"),
                    ("set_call", "DISPATCHED", "APPLIED"), ("set_attempt", "RUNNING", "SUCCEEDED"),
                    ("set_run", "RUNNING", "SUCCEEDED")], {"SUCCEEDED"}, setup=("run", "approve"), command="resume"),
    Case("allowed", [("set_call", "PLANNED", "DISPATCHED"), ("set_call", "DISPATCHED", "APPLIED")], {"SUCCEEDED"},
         gate="allow"),
    Case("rejected", [("set_call", "DISPATCHED", "FAILED"), ("set_attempt", "RUNNING", "ABORTING"),
                      ("set_attempt", "ABORTING", "FAILED_CLEAN"), ("set_run", "RUNNING", "FAILED")], {"FAILED"},
         gate="allow", script=("reject",)),
    Case("lost_response", [("set_call", "DISPATCHED", "UNKNOWN"), ("set_run", "RUNNING", "NEEDS_OPERATOR")],
         {"SUCCEEDED", "FAILED"}, gate="allow", script=("lost",)),
    Case("resolve_applied", [("set_call", "UNKNOWN", "APPLIED")], {"SUCCEEDED", "FAILED"}, gate="allow",
         script=("lost",), setup=("run",), command="resume"),
    Case("resolve_failed", [("set_call", "UNKNOWN", "FAILED")], {"FAILED"}, gate="allow",
         script=("drop", "reject"), setup=("run",), command="resume"),
    Case("pause", [("set_run", "RUNNING", "PAUSED")], {"SUCCEEDED"}, body=PAUSE, gate="allow"),
    Case("policy_denies", [("set_call", "PLANNED", "DENIED")], {"FAILED"}, body=OUTSIDE),
    Case("person_denies", [("set_call", "WAITING_APPROVAL", "DENIED")], {"FAILED"}, setup=("run", "deny"),
         command="resume"),
    Case("cancel_waiting", [("set_call", "WAITING_APPROVAL", "CANCELLED")], {"FAILED"}, setup=("run", "kill"),
         command="resume"),
    Case("cancel_planned", [("set_call", "PLANNED", "CANCELLED")], {"FAILED"}, body=GATHER, gate="allow",
         script=("reject",)),
    Case("rollback", [("set_run", "SUCCEEDED", "ROLLING_BACK"), ("set_call", "APPLIED", "UNDOING"),
                      ("set_call", "UNDOING", "UNDONE"), ("set_run", "ROLLING_BACK", "ROLLED_BACK")], {"ROLLED_BACK"},
         body=TWO, gate="allow", setup=("run",), command="rollback"),
    Case("rollback_fails", [("set_call", "UNDOING", "UNDO_FAILED"), ("set_run", "ROLLING_BACK", "ROLLBACK_FAILED")],
         {"ROLLED_BACK", "ROLLBACK_FAILED", "NEEDS_OPERATOR"}, gate="allow", setup=("run", "undo_reject"),
         command="rollback"),
]
CRASHES = [pytest.param(case, Crash(*transition, when), id=f"{case.name}-{transition[1]}-{transition[2]}-{when}")
           for case in CASES for transition in case.transitions for when in ("before", "after")]


def test_crash_cases_cover_each_call_and_run_state() -> None:
    reached = {(method, new) for case in CASES for method, _, new in case.transitions}
    assert {new for method, new in reached if method == "set_call"} == set(get_args(contracts.CallState.__value__))
    assert {new for method, new in reached if method == "set_run"} == set(get_args(contracts.RunState.__value__))


@pytest.mark.parametrize("case, crash", CRASHES)
def test_sigkill_then_recovery_applies_each_mutation_at_most_once(sandbox: Sandbox, case: Case, crash: Crash) -> None:
    api = sandbox.api
    sandbox.allow(post=case.gate)
    api.script.extend(case.script)
    sandbox.write(case.body)
    for action in case.setup:
        if action == "run":
            sandbox.run()
        elif action == "undo_reject":
            api.script.append("reject")
        elif action == "kill":
            assert sandbox.cli("kill", sandbox.run_id()).code == 0
        else:
            sandbox.decide_all(*(["--deny"] if action == "deny" else []))

    if case.command == "run":
        crashed = sandbox.run(crash)
    elif case.command == "approve":
        approval = sandbox.rows("SELECT approval_id FROM approvals")[0]["approval_id"]
        crashed = sandbox.cli("approve", str(approval), crash=crash)
    else:
        crashed = sandbox.cli(case.command, sandbox.run_id(), "--json", crash=crash)
    assert crashed.code == KILLED, "the selected transition did not occur"

    run_id = sandbox.run_id()
    if case.command == "rollback":
        for _ in range(3):
            if sandbox.state(run_id) != "ROLLED_BACK":
                sandbox.cli("rollback", run_id, "--json")
        final = sandbox.state(run_id)
    else:
        final = sandbox.finish(run_id)
    assert final in case.final

    assert max(Counter(api.applied).values(), default=0) <= 1
    assert max(Counter(api.deleted).values(), default=0) <= 1
    calls = sandbox.calls(run_id)
    assert not [c for c in calls if c["state"] in ("DISPATCHED", "UNDOING", "UNKNOWN")]
    live = [c for c in calls if c["undo_handler"] == "delete_item" and c["state"] in ("APPLIED", "UNDO_FAILED")]
    assert len(live) == len(set(api.applied) - set(api.deleted)), "the journal and the server disagree"
    if final == "SUCCEEDED":
        assert api.applied == ["a"]
    if final == "ROLLED_BACK":
        assert not live


def test_dispatched_is_committed_before_the_first_byte(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(ONE)
    sandbox.run(Crash("set_call", "PLANNED", "DISPATCHED", "after"))
    assert sandbox.api.hits == []
    call = sandbox.calls(sandbox.run_id())[0]
    assert (call["state"], call["undo_handler"], bool(call["external_key"])) == ("DISPATCHED", "delete_item", True)


def test_undo_survives_a_crash_after_applied(sandbox: Sandbox) -> None:
    """No code runs after APPLIED. undo_data must already be in the journal."""
    sandbox.allow(post="allow")
    sandbox.write(ONE)
    sandbox.run(Crash("set_call", "DISPATCHED", "APPLIED", "after"))
    sandbox.cli("rollback", sandbox.run_id(), "--json")
    assert (sandbox.api.applied, sandbox.api.deleted) == (["a"], ["a"])


def test_retry_after_failed_uses_a_new_external_key(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.api.script.append("reject")
    sandbox.write(ONE.replace('"create_one")', '"create_one", retries=1)'))
    assert sandbox.run().code == 0
    keys = [hit.key for hit in sandbox.api.hits]
    assert len(keys) == len(set(keys)) == 2


# Section 3.5: topology.

@pytest.fixture
def store(tmp_path: Path) -> Journal:
    return Journal(tmp_path / ".runtime")


def create(store: Journal, run_id: str = "r1") -> int:
    return store.create_run(run_id, workflow_id="w", code_digest="c", config_digest="f", manifest_digest="m")


def test_pragmas_and_mode(store: Journal, tmp_path: Path) -> None:
    expected = {"journal_mode": "wal", "synchronous": 2, "foreign_keys": 1, "busy_timeout": 5000, "wal_autocheckpoint": 0}
    if sys.platform == "darwin":
        expected["fullfsync"] = 1
    assert {name: store.connection.execute(f"PRAGMA {name}").fetchone()[0] for name in expected} == expected
    assert sys.platform == "win32" or stat.S_IMODE((tmp_path / ".runtime").stat().st_mode) == 0o700


def test_events_are_append_only_and_written_with_the_state(store: Journal) -> None:
    epoch = create(store)
    before = store.connection.execute("SELECT count(*) FROM events").fetchone()[0]
    store.set_run("r1", epoch, "RUNNING", "SUCCEEDED")
    assert store.connection.execute("SELECT count(*) FROM events").fetchone()[0] == before + 1
    for sql in ("UPDATE events SET type = 'x'", "DELETE FROM events"):
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute(sql)


def test_stale_epoch_or_state_cannot_write(store: Journal) -> None:
    epoch = create(store)
    with pytest.raises(journal.OwnershipLost):
        store.set_run("r1", epoch, "FAILED", "SUCCEEDED")
    with pytest.raises(journal.OwnershipLost):
        store.set_run("r1", epoch - 1, "RUNNING", "SUCCEEDED")
    assert store.connection.execute("SELECT state FROM runs").fetchone()[0] == "RUNNING"


def test_one_owner_for_each_run(store: Journal, tmp_path: Path) -> None:
    create(store)
    with pytest.raises(journal.RunLocked):
        Journal(tmp_path / ".runtime").acquire("r1")


def test_non_owner_can_set_control(store: Journal, tmp_path: Path) -> None:
    create(store)
    Journal(tmp_path / ".runtime").set_control("r1", "kill")
    assert store.connection.execute("SELECT control FROM runs").fetchone()[0] == "kill"


def test_writes_wait_for_writer_lock(store: Journal, tmp_path: Path) -> None:
    create(store)
    done = threading.Event()

    def write() -> None:
        Journal(tmp_path / ".runtime").set_control("r1", "kill")
        done.set()

    with open(tmp_path / ".runtime" / "writer.lock", "w") as lock:
        locks.acquire(lock)
        thread = threading.Thread(target=write)
        thread.start()
        assert not done.wait(0.5)
        locks.release(lock)
        assert done.wait(5)
    thread.join()


def test_network_filesystem_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(journal, "is_network_filesystem", lambda path: True)
    with pytest.raises(journal.UnsupportedFilesystem):
        Journal(tmp_path / ".runtime")
