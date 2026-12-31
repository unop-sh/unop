"""Latency and token columns: V01_CONTRACT.md section 3.25."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from support import Sandbox
from unop import journal as journal_module
from unop.journal import ADDED, Journal, OwnershipLost

ARGS: dict[str, Any] = {"workflow_id": "w", "code_digest": "c", "config_digest": "c", "manifest_digest": "m"}
METRICS = ("started_at", "ended_at", "duration_ms", "input_tokens", "output_tokens", "reported_model")

FLOW = '''
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec

class Runner:
    """Answer with the output, model, and tokens that the prompt has."""
    def spec(self, model):
        return RunnerSpec("fake", "1", "asked", {}, RunnerCapabilities("strict", True, "native"))
    async def start(self, req, invoke):
        output, model, *counts = req.prompt.split("/")
        return AgentDone(output, model, dict(zip(("input_tokens", "output_tokens"), map(int, counts))))

wf.runner = Runner()
'''


class Clock:
    now = 1_000_000.0

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(journal_module, "time", clock)
    return clock


def columns(connection: Any, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def old_journal(directory: Path) -> None:
    """A journal without the columns that came later, with one finished run."""
    directory.mkdir()
    connection = sqlite3.connect(directory / "journal.db")
    connection.executescript(journal_module.SCHEMA)
    connection.execute("INSERT INTO runs (run_id, workflow_id, workflow_path, state, epoch, code_digest, config_digest, manifest_digest, output, created_at)"
                       " VALUES ('old', 'w', '', 'SUCCEEDED', 1, 'c', 'c', 'm', '{}', 5.0)")
    connection.execute("INSERT INTO step_attempts (attempt_id, run_id, step_id, step_key, attempt_no, state) VALUES ('a', 'old', 's', 'k', 1, 'SUCCEEDED')")
    connection.commit()
    connection.close()


def test_an_old_journal_gets_the_columns_one_time(tmp_path: Path) -> None:
    old_journal(tmp_path / ".runtime")
    for _ in range(2):
        journal = Journal(tmp_path / ".runtime")
        for table, added in ADDED.items():
            assert added.keys() <= columns(journal.connection, table)
        [row] = journal.recent(5)
        assert row["run_id"] == "old" and row["created_at"] == 5.0 and not any(row[name] for name in METRICS)
        assert journal.attempts("old")[0]["duration_ms"] is None
        journal.close()
    journal = Journal(tmp_path / ".runtime")
    assert journal.create_run("new", **ARGS) == 1 and journal.run("new")["started_at"] is not None
    journal.close()


def test_a_crash_between_two_columns_is_not_a_problem(tmp_path: Path) -> None:
    old_journal(tmp_path / ".runtime")
    connection = sqlite3.connect(tmp_path / ".runtime/journal.db")
    connection.execute("ALTER TABLE runs ADD COLUMN ended_at REAL")
    connection.commit()
    connection.close()
    journal = Journal(tmp_path / ".runtime")
    assert set(METRICS) <= columns(journal.connection, "runs")
    journal.close()


def test_times_are_exact(tmp_path: Path, clock: Clock) -> None:
    journal = Journal(tmp_path / ".runtime")
    journal.create_run("r", **ARGS)
    clock.now += 1.25
    journal.set_attempt("a", 1, None, "RUNNING", run_id="r", step_id="s", step_key="k", attempt_no=1)
    call = {"attempt_id": "a", "ordinal": 0, "generation": 0, "risk": "read", "request": "{}", "request_digest": "d", "external_key": "e"}
    journal.set_call("c", 1, None, "PLANNED", **call)
    clock.now += 60  # a person decides
    assert journal.calls("a")[0]["started_at"] is None
    journal.set_call("c", 1, "PLANNED", "DISPATCHED")
    clock.now += 0.137
    journal.set_call("c", 1, "DISPATCHED", "APPLIED", response="{}", usage=(10, 3, "m"))
    [row] = journal.calls("a")
    assert (row["started_at"], row["ended_at"], row["duration_ms"]) == (1_000_061.25, 1_000_061.387, 137)
    clock.now += 0.5
    journal.set_call("c", 1, "APPLIED", "APPLIED", undo_data="1")
    assert journal.calls("a")[0]["duration_ms"] == 137
    journal.set_attempt("a", 1, "RUNNING", "SUSPENDED")
    assert journal.attempts("r")[0]["ended_at"] is None
    journal.set_attempt("a", 1, "SUSPENDED", "RUNNING")
    journal.set_attempt("a", 1, "RUNNING", "SUCCEEDED", output="1")
    [attempt] = journal.attempts("r")
    assert attempt["duration_ms"] == 60_637 and attempt["ended_at"] == clock.now
    clock.now += 0.001
    journal.set_run("r", 1, "RUNNING", "SUCCEEDED")
    assert journal.run("r")["duration_ms"] == 61_888
    clock.now += 86_400  # a rollback on the next day is not a part of the run
    journal.set_run("r", 1, "SUCCEEDED", "ROLLING_BACK")
    journal.set_run("r", 1, "ROLLING_BACK", "ROLLED_BACK")
    assert journal.run("r")["duration_ms"] == 61_888
    journal.close()


def test_the_time_of_a_person_is_not_the_time_of_the_work(tmp_path: Path, clock: Clock) -> None:
    journal = Journal(tmp_path / ".runtime")
    journal.create_run("r", **ARGS)
    for name in ("a", "b"):
        journal.set_attempt(name, 1, None, "RUNNING", run_id="r", step_id=name, step_key=name, attempt_no=1)
        journal.set_call(f"{name}1", 1, None, "PLANNED", attempt_id=name, ordinal=0, generation=0, risk="mutate", request="{}", request_digest="d", external_key=name)
    clock.now += 1
    journal.set_call("a1", 1, "PLANNED", "WAITING_APPROVAL", approval=("ap", "d", 2_000_000))
    clock.now += 10  # the prompt is open. b works
    journal.set_call("b1", 1, "PLANNED", "DISPATCHED")
    journal.set_call("b1", 1, "DISPATCHED", "APPLIED", response="{}")
    journal.set_attempt("b", 1, "RUNNING", "SUCCEEDED", output="1")
    journal.set_attempt("a", 1, "RUNNING", "SUSPENDED")
    journal.set_run("r", 1, "RUNNING", "WAITING_APPROVAL")
    clock.now += 100
    assert journal.decide("ap", True, "uid:1")
    clock.now += 5  # nobody resumes the run
    journal.set_run("r", 1, "WAITING_APPROVAL", "RUNNING")
    journal.set_attempt("a", 1, "SUSPENDED", "RUNNING")
    journal.set_call("a1", 1, "WAITING_APPROVAL", "DISPATCHED", action_digest="d")
    clock.now += 2
    journal.set_call("a1", 1, "DISPATCHED", "APPLIED", response="{}")
    journal.set_attempt("a", 1, "RUNNING", "SUCCEEDED", output="1")
    journal.set_run("r", 1, "RUNNING", "SUCCEEDED")

    def times(row: Any) -> tuple[int, int, int]:
        return row["duration_ms"], row["wait_ms"], row["exec_ms"]
    assert times(journal.calls("a")[0]) == (2_000, 115_000, 2_000) and times(journal.calls("b")[0]) == (0, 0, 0)
    assert [times(row) for row in journal.attempts("r")] == [(118_000, 115_000, 3_000), (11_000, 0, 11_000)]
    assert times(journal.run("r")) == (118_000, 115_000, 3_000)
    journal.close()


def test_a_call_with_an_unknown_effect_has_no_end(tmp_path: Path, clock: Clock) -> None:
    journal = Journal(tmp_path / ".runtime")
    journal.create_run("r", **ARGS)
    journal.set_attempt("a", 1, None, "RUNNING", run_id="r", step_id="s", step_key="k", attempt_no=1)
    call = {"attempt_id": "a", "generation": 0, "risk": "mutate", "request": "{}", "request_digest": "d", "external_key": "e"}
    for ordinal, name in enumerate(("known", "settled")):
        journal.set_call(name, 1, None, "PLANNED", ordinal=ordinal, **call)
        journal.set_call(name, 1, "PLANNED", "DISPATCHED")
        journal.set_call(name, 1, "DISPATCHED", "UNKNOWN")
    assert [row["ended_at"] for row in journal.calls("a")] == [None, None]
    clock.now += 2
    journal.set_call("known", 1, "UNKNOWN", "APPLIED")
    journal.set_call("settled", 1, "UNKNOWN", "APPLIED", settled_by="uid:1")
    assert [row["duration_ms"] for row in journal.calls("a")] == [2000, None]
    journal.close()


def test_tokens_and_state_are_one_transaction(tmp_path: Path) -> None:
    journal = Journal(tmp_path / ".runtime")
    journal.create_run("r", **ARGS)
    journal.set_attempt("a", 1, None, "RUNNING", run_id="r", step_id="s", step_key="k", attempt_no=1)
    with pytest.raises(OwnershipLost):  # the call does not exist
        journal.set_call("absent", 1, "DISPATCHED", "APPLIED", attempt_id="a", usage=(5, 5, "m"))
    assert journal.run("r")["input_tokens"] is None and journal.attempts("r")[0]["input_tokens"] is None
    journal.close()


def test_tokens_of_several_steps(sandbox: Sandbox) -> None:
    pytest.importorskip("unop_graphql")
    from unop_graphql import engine

    sandbox.write(FLOW + '''
@wf.step("first")
async def first(ctx):
    return [await ctx.agent.run("a/small/100/10"), await ctx.agent.run("b/large/7/2")]

@wf.step("second", retries=1)
async def second(ctx):
    answer = await ctx.agent.run("c/small/1000/1" if ctx.attempt["attempt_no"] == 1 else "4/small/30/3", output_type=int)
    return answer

@wf.step("third")
async def third(ctx):
    return await ctx.agent.run("d/")  # this runner gives no model and no numbers
''')
    result = sandbox.run()
    assert result.code == 0, result.err
    [run] = json.loads(sandbox.cli("runs", "--json").out)
    assert (run["input_tokens"], run["output_tokens"], run["reported_model"]) == (1137, 16, "small, large")  # the wrong answer also used tokens
    assert run["duration_ms"] == round((run["ended_at"] - run["started_at"]) * 1000)
    steps = [(row["step_id"], row["input_tokens"], row["output_tokens"], row["reported_model"]) for row in sandbox.rows("SELECT * FROM step_attempts ORDER BY rowid")]
    assert steps == [("first", 107, 12, "small, large"), ("second", 1000, 1, "small"), ("second", 30, 3, "small"), ("third", None, None, None)]

    metrics = "startedAt endedAt durationMs waitMs execMs"
    query = f"{{ summary {{ inputTokens outputTokens totalDurationMs averageDurationMs maximumDurationMs }} runs {{ {metrics} inputTokens outputTokens reportedModel" \
            f" attempts {{ step {metrics} inputTokens reportedModel calls {{ {metrics} }} }} }} }}"
    data = engine.run(sandbox.work, query)["data"]
    [seen] = data["runs"]
    assert (seen["startedAt"], seen["endedAt"], seen["durationMs"]) == tuple(run[name] for name in METRICS[:3])
    assert (seen["waitMs"], seen["execMs"]) == (0, run["duration_ms"])
    assert (seen["inputTokens"], seen["outputTokens"], seen["reportedModel"]) == (1137, 16, "small, large")
    assert [step["inputTokens"] for step in seen["attempts"]] == [107, 1000, 30, None]
    assert all(call["durationMs"] >= 0 for step in seen["attempts"] for call in step["calls"] if call["endedAt"])
    assert data["summary"] == {"inputTokens": 1137, "outputTokens": 16, **dict.fromkeys(("totalDurationMs", "averageDurationMs", "maximumDurationMs"), run["duration_ms"])}

    # a replay and a rollback use no tokens
    assert sandbox.cli("replay", run["run_id"], "--mode", "verify").code == 0
    assert json.loads(sandbox.cli("runs", "--json").out)[0]["input_tokens"] == 1137


def test_graphql_reads_a_journal_of_an_older_version(tmp_path: Path) -> None:
    pytest.importorskip("unop_graphql")
    from unop_graphql import engine

    old_journal(tmp_path / ".runtime")
    answer = engine.run(tmp_path, "{ summary { inputTokens averageDurationMs } runs { runId createdAt durationMs inputTokens attempts { step durationMs } } }")
    assert answer == {"data": {"summary": {"inputTokens": 0, "averageDurationMs": None}, "runs": [
        {"runId": "old", "createdAt": 5.0, "durationMs": None, "inputTokens": None, "attempts": [{"step": "s", "durationMs": None}]}]}}
