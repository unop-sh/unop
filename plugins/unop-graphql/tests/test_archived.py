"""includeArchived: runs that only an archive has."""

import json
from pathlib import Path
from typing import Any

import pytest
from unop import retention
from unop.journal import Journal
from unop.schema import Retention
from unop_graphql import engine

RUNS = "query ($cold: Boolean, $limit: Int, $before: Float) { runs(includeArchived: $cold, limit: $limit, before: $before) { runId state output createdAt events { seq type } } }"


def ask(root: Path, query: str, **variables: Any) -> Any:
    answer = engine.run(root, query, variables)
    assert "errors" not in answer, answer
    return answer["data"]


def problem(root: Path, query: str) -> str:
    return str(engine.run(root, query)["errors"][0]["message"])


@pytest.fixture(params=["gzip", "xz", "none"])
def box(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Runs r0 to r3. An archive has all of them, and the journal has r2 and r3."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    journal = Journal(tmp_path / ".runtime")
    for number in range(4):
        name = f"r{number}"
        journal.create_run(name, workflow_id="w", code_digest="c", config_digest="c", manifest_digest="m")
        journal.set_attempt(f"a{number}", 1, None, "RUNNING", run_id=name, step_id="s", step_key="k", attempt_no=1)
        journal.set_attempt(f"a{number}", 1, "RUNNING", "SUCCEEDED", output="1")
        journal.set_run(name, 1, "RUNNING", "SUCCEEDED", output=json.dumps(name * 50_000))
        if number % 2:
            retention.archive(journal, tmp_path, Retention(compression=request.param), None)  # two files
    for name in ("r0", "r1"):
        assert journal.prune_run(name) == [name]
    journal.close()
    return tmp_path


def test_runs(box: Path) -> None:
    assert [run["runId"] for run in ask(box, RUNS)["runs"]] == ["r3", "r2"]
    runs = ask(box, RUNS, cold=True)["runs"]
    assert [run["runId"] for run in runs] == ["r3", "r2", "r1", "r0"]  # each run one time
    assert runs[3]["output"] == "r0" * 50_000 and runs[3]["events"][0]["type"] == "run.RUNNING"
    page = ask(box, RUNS, cold=True, limit=3)["runs"]
    assert [run["runId"] for run in ask(box, RUNS, cold=True, before=page[-1]["createdAt"])["runs"]] == ["r0"]


def test_one_run_and_events(box: Path) -> None:
    query = "query ($cold: Boolean) { run(id: \"r0\", includeArchived: $cold) { runId durationMs attempts { step state } } }"
    assert ask(box, query, cold=False)["run"] is None
    assert ask(box, query, cold=True)["run"]["attempts"] == [{"step": "s", "state": "SUCCEEDED"}]
    assert ask(box, '{ run(id: "absent", includeArchived: true) { runId } }')["run"] is None
    events = ask(box, "{ events(includeArchived: true, limit: 200) { seq runId } }")["events"]
    assert [event["seq"] for event in events] == sorted({event["seq"] for event in events}) and {event["runId"] for event in events} == {"r0", "r1", "r2", "r3"}
    rest = ask(box, "query ($seq: Int) { events(includeArchived: true, after: $seq, limit: 2) { seq } }", seq=events[1]["seq"])["events"]
    assert rest == [{"seq": event["seq"]} for event in events[2:4]]
    assert {event["runId"] for event in ask(box, '{ events(runId: "r1", includeArchived: true) { runId } }')["events"]} == {"r1"}


def test_the_same_limits(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "limit must be" in problem(box, "{ runs(includeArchived: true, limit: 201) { runId } }")
    with monkeypatch.context() as patch:
        patch.setattr(engine, "MAX_ROWS", 3)
        assert "more than 3 rows" in problem(box, "{ runs(includeArchived: true) { runId } }")
    with monkeypatch.context() as patch:
        patch.setattr(engine, "MAX_COLD", 1000)
        assert "the archives have more than" in problem(box, "{ runs(includeArchived: true) { runId } }")
    with monkeypatch.context() as patch:
        patch.setattr(engine, "MAX_S", -1.0)
        assert engine.run(box, "{ runs(includeArchived: true) { runId } }").get("errors")


def test_a_damaged_archive_is_an_error_and_nothing_is_written(box: Path) -> None:
    before = {path: path.stat().st_mtime_ns for path in (box / ".runtime/archive").iterdir()}
    ask(box, RUNS, cold=True)
    assert before == {path: path.stat().st_mtime_ns for path in (box / ".runtime/archive").iterdir()}
    newest = max(before)
    newest.write_bytes(newest.read_bytes()[:-30])
    assert newest.name in problem(box, "{ runs(includeArchived: true) { runId } }")
    assert ask(box, "{ runs { runId } }")["runs"]
