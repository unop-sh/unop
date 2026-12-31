"""unop verify-log finds changed, deleted, and moved rows."""

import contextlib
import sqlite3
from pathlib import Path

import pytest
from support import Sandbox
from unop import cli
from unop.journal import Journal

CHANGES = {"event": "UPDATE events SET payload = '{\"actor\": \"eve\"}' WHERE seq = 2", "deleted": "DELETE FROM events WHERE seq = 2",
           "time": "UPDATE events SET at = at - 60 WHERE seq = 1", "row": "UPDATE runs SET state = 'SUCCEEDED' WHERE run_id = 'a'",
           "wrong form": "UPDATE events SET payload = '[]' WHERE seq = 1"}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    journal = Journal(tmp_path / ".runtime")
    for run_id in "ab":
        journal.create_run(run_id, workflow_id="w", workflow_path="w.py", code_digest="c", config_digest="c", manifest_digest="m", input={}, parent_run_id=None)
        journal.set_control(run_id, "pause")
        journal.set_control(run_id, "kill")
    journal.close()
    return tmp_path


def test_a_correct_journal(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["verify-log"]) == 0
    assert capsys.readouterr().out.count("OK ") == 2
    assert cli.main(["verify-log", "absent"]) != 0


@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_journal(folder: Path, capsys: pytest.CaptureFixture[str], change: str) -> None:
    with sqlite3.connect(folder / ".runtime/journal.db") as database:
        with pytest.raises(sqlite3.IntegrityError) if "events" in CHANGES[change] else contextlib.nullcontext():
            database.execute(CHANGES[change])
        for (name,) in database.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            database.execute(f"DROP TRIGGER {name}")
        database.execute(CHANGES[change])
    assert cli.main(["verify-log"]) == 1
    out = capsys.readouterr().out
    assert "BAD  a" in out and "OK   b" in out
    assert cli.main(["verify-log", "b"]) == 0


def test_the_actor_is_in_the_events_and_the_chain_stays_correct(folder: Path) -> None:
    assert cli.main(["kill", "a", "--as", "hub/alice"]) == 0
    with sqlite3.connect(folder / ".runtime/journal.db") as database:
        [last] = database.execute("SELECT payload ->> 'actor' FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    assert last.startswith("hub/alice (uid:") and cli.main(["verify-log"]) == 0
    for name in ("Alice\nroot", "alice (uid:0)", "-x", ""):
        with pytest.raises(SystemExit):
            cli.main(["kill", "a", "--as", name])


@pytest.mark.parametrize(("command", "states"), [(("approve",), ["PENDING", "GRANTED", "CONSUMED"]), (("approve", "--deny"), ["PENDING", "DENIED", "DENIED"]), (("kill",), ["PENDING", "PENDING", "EXPIRED"])])
def test_an_approval_has_the_state_of_its_decision(sandbox: Sandbox, command: tuple[str, ...], states: list[str]) -> None:
    sandbox.write('@wf.step("gate")\nasync def gate(ctx): return await ctx.approve("Go?")\n')
    waiting = sandbox.run().json
    decide = [*command, waiting["run_id"] if command == ("kill",) else waiting["approvals"][0]["approval_id"]]
    for state, step in zip(states, ([], decide, ["resume", waiting["run_id"]])):
        if step:
            sandbox.cli(*step)
        assert [row["state"] for row in sandbox.rows("SELECT state FROM approvals")] == [state] and sandbox.cli("verify-log").code == 0
        for other in {"PENDING", "GRANTED", "DENIED"} - {state, *(["GRANTED"] if state == "CONSUMED" else ["PENDING"] if state == "EXPIRED" else [])}:
            sandbox.tamper("UPDATE approvals SET state = ?", other)
            assert "was changed" in sandbox.cli("verify-log").out, (state, other)
        sandbox.tamper("UPDATE approvals SET state = ?", state)
