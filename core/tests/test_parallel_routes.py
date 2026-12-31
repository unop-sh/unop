"""Parallel branches of [[routes]]: V01_CONTRACT.md section 3.10, rule 5."""

import json
from typing import Any

import pytest
from pydantic import ValidationError
from support import Crash, Sandbox, wait_until
from unop.routes import Edge, RouteTable, edges, problems, text

STEPS = ["sort", "log", "tell", "page", "close"]
BODY = '''
import asyncio, pathlib

def seen(name):
    pathlib.Path(name + ".at").touch()

async def until(name):
    for _ in range(400):
        if pathlib.Path(name + ".at").exists():
            return
        await asyncio.sleep(0.02)
    raise RuntimeError("no " + name)

@wf.step("sort")
async def sort(ctx): return {"level": 1}
'''


def route(**table: Any) -> RouteTable:
    return RouteTable.model_validate({"from": "sort", "to": ["log", "tell"]} | table)


def steps(**bodies: str) -> str:
    return BODY + "".join(f'\n@wf.step("{name}")\nasync def {name}(ctx):\n    {body}\n' for name, body in bodies.items())


def routes(box: Sandbox, *tables: str) -> None:
    (box.work / "routes.toml").write_text("".join(f"[[routes]]\n{table}\n" for table in tables))


def states(box: Sandbox) -> dict[str, str]:
    return {row["step_id"]: row["state"] for row in box.rows("SELECT step_id, state FROM step_attempts ORDER BY rowid")}


# The table and its check.


@pytest.mark.parametrize("table", [
    {"to": []}, {"to": ["log", "log"]}, {"to": "log", "join": "all"}, {"to": "log", "join_to": "close"}, {"join": "some"}, {"to": ["log", 1]}])
def test_wrong_table(table: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        route(**table)


@pytest.mark.parametrize(("tables", "words"), [
    ([{"to": ["log", "sort"]}], "route from sort to sort: the target must be a later step"),
    ([{"from": "page", "to": ["close", "log"]}], "must be a later step"),
    ([{"from": "tell", "to": ["page", "close"], "join_to": "log"}], "route from tell to log: the target must be a later step"),
    ([{"join_to": "absent"}], "no step absent"), ([{"to": ["log", "absent"]}], "no step absent"),
    ([{"to": ["log", "page"], "join_to": "tell"}], "join_to tell must come after"),
    ([{}, {"from": "log", "to": "page"}, {"from": "tell", "to": "page"}], "step page is in two branches"),
    ([{"to": ["log", "tell"]}, {"from": "log", "to": "tell"}], "step tell is in two branches"),
    ([{"to": ["log", "end"], "join": "any"}], "a branch to end has no step")])
def test_problems(tables: list[dict[str, Any]], words: str) -> None:
    assert any(words in problem for problem in problems([route(**table) for table in tables], STEPS))


def test_edges_and_text() -> None:
    assert problems([route(join_to="close")], STEPS) == problems([route(to=["log", "end"])], STEPS) == problems([route()], STEPS) == []
    assert edges([], STEPS[:2]) == [Edge("sort", "log", None), Edge("log", "end", None)]
    assert edges([route()], STEPS) == [Edge("sort", "log", 0), Edge("sort", "tell", 0), Edge("log", "page", None, "all"), Edge("tell", "page", None, "all"),
                                       Edge("page", "close", None), Edge("close", "end", None)]
    longer = [route(join="any", join_to="close"), route(**{"from": "log", "to": "page"}), route(**{"from": "tell", "to": "end", "field": "x", "equals": 1})]
    assert problems(longer, STEPS) == []
    assert set(edges(longer, STEPS)) == {Edge("sort", "log", 0), Edge("sort", "tell", 0), Edge("log", "page", 1), Edge("page", "close", None, "any"),
                                         Edge("tell", "close", 2, "any"), Edge("tell", "close", None, "any"), Edge("close", "end", None)}
    assert text(route(join_to="close").table()) == "from=sort to=log+tell join=all join_to=close"
    assert route(to="log").table() == {"from": "sort", "to": "log"}


def test_check_refuses_a_cycle(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "log"\nto = ["tell", "sort"]')
    sandbox.write(steps(log="return 1", tell="return 2"))
    result = sandbox.cli("check", str(sandbox.workflow), "--json")
    assert result.code == 1 and any("must be a later step" in item for item in json.loads(result.out)["problems"])
    assert sandbox.run().code == 1 and "sort" not in states(sandbox)


def test_a_wrong_table_is_one_line_with_the_key(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nto = ["log"]\njoin = "some"')
    sandbox.write(steps(log="return 1"), accept=False)
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 1 and result.err.splitlines()[-1].startswith("unop: ") and "RouteTable.join: Input should be 'all' or 'any'" in result.err.splitlines()[-1]


# Runs.


def test_all_branches_run_at_the_same_time(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]\njoin_to = "close"')
    sandbox.write(steps(log='seen("log"); await until("tell"); return "logged"', tell='seen("tell"); await until("log"); return "told"',
                        page='return "never"', close='return "closed"'))
    result = sandbox.run()
    assert result.json["output"] == "closed", result
    assert set(states(sandbox)) == {"sort", "log", "tell", "close"}
    assert sandbox.cli("replay", sandbox.run_id(), "--mode", "verify", "--json").json["result"] == "MATCH"


def test_the_output_of_the_branches_and_a_nested_list(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nfield = "level"\nequals = 1\nto = ["log", "close"]\njoin_to = "end"', 'from = "log"\nto = ["tell", "page"]')
    sandbox.write(steps(log="return 1", tell="return 2", page="return 3", close="return 4"))
    assert sandbox.run().json["output"] == {"log": {"tell": 2, "page": 3}, "close": 4}
    assert sandbox.cli("replay", sandbox.run_id(), "--mode", "verify", "--json").json["result"] == "MATCH"


def test_a_failure_undoes_the_other_branch(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]')
    sandbox.write(steps(log='await create(ctx, "a"); seen("made"); await asyncio.sleep(30)', tell='await until("made"); raise RuntimeError("no")', page="return 1"))
    result = sandbox.run()
    assert result.json["state"] == "FAILED" and "page" not in states(sandbox)
    assert [row["state"] for row in sandbox.calls(sandbox.run_id()) if row["undo_handler"]] == ["UNDONE"]


GROUP = """
async def bad(): raise ValueError

async def group():
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(bad())
    except* ValueError:
        pass

"""


@pytest.mark.parametrize("join", ["all", "any"])
@pytest.mark.parametrize("after", ['await create(ctx, "b")', "return 1"])
def test_a_step_that_handled_a_failed_task_group_also_stops(sandbox: Sandbox, join: str, after: str) -> None:
    """Task.cancelling() of Python 3.12 stays true after such a group. The step must send nothing after the end of its branch, and its call is undone."""
    sandbox.allow(post="allow")
    routes(sandbox, f'from = "sort"\nto = ["log", "tell"]\njoin = "{join}"\njoin_to = "close"')
    sandbox.write(GROUP + steps(log=f'await create(ctx, "a"); await group(); seen("made"); await asyncio.sleep(1); {after}',
                                tell='await until("made")' + ('; raise RuntimeError("no")' if join == "all" else ""), close="return 1"))
    result = sandbox.run()
    assert result.json["state"] == ("FAILED" if join == "all" else "SUCCEEDED"), result
    assert sandbox.api.applied == ["a"] and sandbox.api.deleted == ["a"] and states(sandbox)["log"] == "FAILED_CLEAN"


def test_the_first_branch_wins_and_the_other_is_undone(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    routes(sandbox, 'from = "sort"\nto = ["log", "tell", "page"]\njoin = "any"\njoin_to = "close"')
    sandbox.write(steps(log='await create(ctx, "slow"); seen("made"); await asyncio.sleep(30)', tell='await until("made"); return (await create(ctx, "fast")).body["id"]',
                        page='raise RuntimeError("this branch fails first")', close='return (await create(ctx, "after")).body["id"]'))
    result = sandbox.run()
    run = sandbox.run_id()
    assert result.json["state"] == "SUCCEEDED", result
    assert states(sandbox) == {"sort": "SUCCEEDED", "log": "FAILED_CLEAN", "tell": "SUCCEEDED", "page": "FAILED_CLEAN", "close": "SUCCEEDED", "undo:delete_item": "SUCCEEDED"}
    assert sandbox.api.applied == ["slow", "fast", "after"] and sandbox.api.deleted == ["slow"]
    assert sandbox.cli("replay", run, "--mode", "verify", "--json").json["result"] == "MATCH"
    assert sandbox.cli("verify-log").code == 0
    assert sandbox.cli("rollback", run).code == 0 and sandbox.state(run) == "ROLLED_BACK"


def test_no_branch_succeeds(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]\njoin = "any"')
    sandbox.write(steps(log='raise RuntimeError("one")', tell='raise RuntimeError("two")', page="return 1"))
    assert sandbox.run().json["state"] == "FAILED" and "page" not in states(sandbox)


@pytest.mark.parametrize("join", ["all", "any"])
def test_an_approval_in_a_branch(sandbox: Sandbox, join: str) -> None:
    routes(sandbox, f'from = "sort"\nto = ["log", "tell"]\njoin = "{join}"')
    sandbox.write(steps(log='return (await create(ctx, "log")).body["id"]', tell='return (await create(ctx, "tell")).body["id"]' if join == "all" else 'raise RuntimeError("no")',
                        page='return "after"'))
    assert sandbox.run().code == 75
    run = sandbox.run_id()
    assert sandbox.state(run) == "WAITING_APPROVAL" and sandbox.api.mutations() == 0 and "page" not in states(sandbox)
    assert sandbox.finish(run) == "SUCCEEDED"
    assert sorted(sandbox.api.applied) == (["log", "tell"] if join == "all" else ["log"])
    assert sandbox.cli("replay", run, "--mode", "verify", "--json").json["result"] == "MATCH"


def test_a_branch_that_waits_for_a_person_can_lose(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]\njoin = "any"')
    sandbox.write(steps(log='await create(ctx, "log")', tell='await asyncio.sleep(1); return "read only"', page='return "after"'))
    result = sandbox.run()
    assert result.json["output"] == "after", result
    assert states(sandbox)["log"] == "FAILED_CLEAN" and sandbox.api.mutations() == 0
    [call] = sandbox.calls(sandbox.run_id())
    assert call["state"] == "CANCELLED", dict(call)
    assert sandbox.cli("replay", sandbox.run_id(), "--mode", "verify", "--json").json["result"] == "MATCH"


def test_rollback_in_descending_applied_seq(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]')
    sandbox.write(steps(log='await create(ctx, "a"); seen("a"); await until("b"); await create(ctx, "c")', tell='await until("a"); await create(ctx, "b"); seen("b")',
                        page='await create(ctx, "d")'))
    assert sandbox.run().json["state"] == "SUCCEEDED"
    run = sandbox.run_id()
    assert sandbox.api.applied == ["a", "b", "c", "d"]
    assert sandbox.cli("rollback", run).code == 0
    made = [row["call_id"] for row in sandbox.rows("SELECT call_id FROM tool_calls WHERE undo_handler IS NOT NULL ORDER BY applied_seq DESC")]
    undone = [json.loads(row["payload"])["call"] for row in sandbox.rows("SELECT payload FROM events WHERE type = 'call.UNDONE' ORDER BY seq")]
    assert undone == made and len(made) == 4


def test_kill_and_pause(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]\njoin = "any"')
    sandbox.write(steps(log='seen("log")\n    while not pathlib.Path("go").exists(): await asyncio.sleep(0.05)\n    return 1', tell='seen("tell"); await asyncio.sleep(60)', page="return 2"))
    process = sandbox.popen()
    wait_until(lambda: (sandbox.work / "log.at").exists() and (sandbox.work / "tell.at").exists(), process)
    run = sandbox.run_id()
    assert sandbox.cli("pause", run).code == 0
    process.communicate(timeout=20)
    assert sandbox.state(run) == "PAUSED" and set(states(sandbox).values()) == {"SUCCEEDED", "SUSPENDED"}
    (sandbox.work / "go").touch()
    assert sandbox.cli("resume", run, "--json").json["output"] == 2
    (sandbox.work / "go").unlink()
    (sandbox.work / "log.at").unlink()
    process = sandbox.popen()
    wait_until(lambda: (sandbox.work / "log.at").exists(), process)
    [other] = [row["run_id"] for row in sandbox.rows("SELECT run_id FROM runs WHERE run_id != ?", run)]
    assert sandbox.cli("kill", other).code == 0
    process.communicate(timeout=20)
    assert sandbox.state(other) == "FAILED"
    assert not sandbox.rows("SELECT 1 FROM step_attempts WHERE run_id = ? AND state IN ('RUNNING', 'SUSPENDED')", other)


def test_a_crash_after_the_first_success_keeps_the_winner(sandbox: Sandbox) -> None:
    """The process stops before the other branch is closed. The resume closes it and does not start it again."""
    sandbox.allow(post="allow")
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]\njoin = "any"')
    sandbox.write(steps(log='await create(ctx, "slow"); seen("made"); await asyncio.sleep(30)', tell='await until("made"); return "won"', page='return "after"'))
    sandbox.run(crash=Crash("set_attempt", "RUNNING", "ABORTING", "before"))
    run = sandbox.run_id()
    assert states(sandbox)["tell"] == "SUCCEEDED" and states(sandbox)["log"] in ("RUNNING", "ABORTING")
    result = sandbox.cli("resume", run, "--json")
    assert result.json["output"] == "after", result
    assert states(sandbox)["log"] == "FAILED_CLEAN" and (sandbox.api.applied, sandbox.api.deleted) == (["slow"], ["slow"])
    assert len(sandbox.rows("SELECT 1 FROM step_attempts WHERE step_id = 'log'")) == 1


def test_the_first_branch_can_reuse_the_result_of_an_earlier_run(sandbox: Sandbox) -> None:
    routes(sandbox, 'from = "sort"\nto = ["log", "tell"]\njoin = "any"')
    sandbox.write(steps(log="await asyncio.sleep(30)", tell='open("count", "a").write("x"); return "told"', page='return "after"').replace('@wf.step("tell")', '@wf.step("tell", scope="workflow")'))
    results = [sandbox.run() for _ in range(2)]
    assert [result.json["output"] for result in results] == ["after", "after"], results
    assert (sandbox.work / "count").read_text() == "x"  # before the replays: they execute the Python code of the step
    assert [sandbox.cli("replay", result.json["run_id"], "--mode", "verify", "--json").json["result"] for result in results] == ["MATCH", "MATCH"]


def test_a_failed_nested_branch_does_not_stop_the_outer_race(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    routes(sandbox, 'from = "sort"\nto = ["log", "close"]\njoin = "any"\njoin_to = "end"', 'from = "log"\nto = ["tell", "page"]')
    sandbox.write(steps(log="return 1", tell='await create(ctx, "x"); seen("made"); await asyncio.sleep(30)', page='await until("made"); raise RuntimeError("no")',
                        close='await asyncio.sleep(3); return "closed"'))
    result = sandbox.run()
    assert result.json["output"] == {"close": "closed"}, result
    assert (sandbox.api.applied, sandbox.api.deleted) == (["x"], ["x"])
    assert sandbox.cli("replay", sandbox.run_id(), "--mode", "verify", "--json").json["result"] == "MATCH"
