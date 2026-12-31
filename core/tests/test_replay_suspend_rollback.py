"""V01_CONTRACT.md sections 3.2 to 3.5."""

import hashlib
import json

import pytest
from support import Sandbox, wait_until
from unop import runtime

FLOW = '''
@wf.step("fetch_item")
async def fetch_item(ctx):
    note = ctx.read("note.txt").decode()
    return (await ctx.request("api", "GET", "/v1/source")).body["path"] + note

@wf.step("apply_item")
async def apply_item(ctx, source):
    return (await create(ctx, "a")).body

@wf.main
async def main(ctx):
    return await apply_item(ctx, await fetch_item(ctx))
'''
AGENT = '''import runners, urllib.request, json
wf = Workflow(runner=runners.SuspendingRunner())
@wf.tool(risk="mutate", irreversible=True)
async def create_item(ctx, name):
    urllib.request.urlopen(urllib.request.Request("{url}/v1/items", json.dumps({{"name": name}}).encode(),
                                                  {{"Idempotency-Key": ctx.call_id}}))
@wf.step("agent_step")
async def agent_step(ctx):
    return await ctx.agent.run("go", output_type=str, tools=["create_item"])
'''
THREE = '''
@wf.step("first")
async def first(ctx):
    await create(ctx, "a")
    await create(ctx, "b")
@wf.step("second")
async def second(ctx):
    await create(ctx, "c")
'''


def h(tag: str, *values: object) -> str:
    text = json.dumps(values, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"unop/v1/{tag}\0{text}".encode()).hexdigest()


def test_key_and_fingerprint_are_separate() -> None:
    assert runtime.step_key("r1", "w", "s", 0) == h("key", "r1", "w", "s", 0)
    assert runtime.fingerprint({"a": 1}, "code", "lock", {}, "0.1") == h("fp", {"a": 1}, "code", "lock", {}, "0.1")
    assert runtime.external_key("r1", "K", 0, 0) == h("ext", "r1", "K", 0, 0)


@pytest.fixture
def done(sandbox: Sandbox) -> tuple[Sandbox, str]:
    """A completed FLOW run. The hit list is empty."""
    (sandbox.work / "note.txt").write_text("v1")
    sandbox.write(FLOW)
    run_id = sandbox.succeed()
    assert sandbox.api.applied == ["a"]
    sandbox.api.hits.clear()
    return sandbox, run_id


def edit(box: Sandbox, old: str, new: str) -> None:
    text = box.workflow.read_text()
    assert old in text
    box.workflow.write_text(text.replace(old, new))
    box.accept()


def test_cached_replay_sends_nothing(done: tuple[Sandbox, str]) -> None:
    box, run_id = done
    result = box.cli("replay", run_id, "--json")
    assert (result.code, result.json["result"], result.json["output"]) == (0, "HIT", {"id": "a"})
    assert box.api.hits == []


def test_cached_replay_detects_changed_code(done: tuple[Sandbox, str]) -> None:
    box, run_id = done
    edit(box, "async def main", "# edit\nasync def main")
    result = box.cli("replay", run_id, "--json").json
    assert (result["result"], result["component"]) == ("STALE", "code")
    assert box.api.hits == []


def test_cached_replay_detects_changed_trace(done: tuple[Sandbox, str]) -> None:
    box, run_id = done
    (box.work / "note.txt").write_text("v2")
    result = box.cli("replay", run_id, "--json").json
    assert result["result"] == "STALE"
    assert "note.txt" in result["component"]
    assert box.api.hits == []


def test_verify_compares_requests(done: tuple[Sandbox, str]) -> None:
    box, run_id = done
    edit(box, "async def main", "# edit\nasync def main")
    assert box.cli("replay", run_id, "--mode", "verify", "--json").json["result"] == "MATCH"
    edit(box, 'create(ctx, "a")', 'create(ctx, "z")')
    assert box.cli("replay", run_id, "--mode", "verify", "--json").json["result"] == "DIVERGED"
    assert box.api.hits == []


def test_fork_pins_earlier_steps_and_uses_new_keys(done: tuple[Sandbox, str]) -> None:
    box, run_id = done
    old_key = box.calls(run_id)[0]["external_key"]
    assert box.cli("rollback", run_id, "--json").code == 0
    box.api.hits.clear()
    edit(box, "async def main", "# edit\nasync def main")
    forked = str(box.cli("replay", run_id, "--mode", "fork", "--from", "apply_item", "--json").json["run_id"])
    assert forked != run_id
    assert box.finish(forked) == "SUCCEEDED"
    assert [hit.method for hit in box.api.hits] == ["POST"]
    assert box.calls(forked)[0]["external_key"] != old_key
    assert box.rows("SELECT parent_run_id FROM runs WHERE run_id = ?", forked)[0][0] == run_id
    assert box.state(run_id) == "ROLLED_BACK"


def test_a_fork_without_a_pinned_step_leaves_no_run(done: tuple[Sandbox, str]) -> None:
    box, run_id = done
    step = str(box.rows("SELECT step_id FROM step_attempts ORDER BY rowid")[0]["step_id"])
    edit(box, f'"{step}"', '"renamed"')
    refused = box.cli("replay", run_id, "--mode", "fork", "--from", "apply_item", "--json")
    assert refused.code == 1 and f"the workflow has no step {step}" in refused.err
    assert [row["run_id"] for row in box.rows("SELECT run_id FROM runs")] == [run_id]


@pytest.mark.parametrize("scope, applied", [("run", 2), ("workflow", 1)])
def test_default_key_scope_is_one_run(sandbox: Sandbox, scope: str, applied: int) -> None:
    sandbox.allow(post="allow")
    sandbox.write(f'@wf.step("create_one", key="fixed", scope="{scope}")\n'
                  'async def create_one(ctx):\n    return (await create(ctx, "a")).body\n')
    assert (sandbox.run().code, sandbox.run().code) == (0, 0)
    assert len(sandbox.api.applied) == applied


def test_suspend_exits_75_and_approve_does_not_run(sandbox: Sandbox) -> None:
    sandbox.write(THREE)
    assert sandbox.run().code == 75
    run_id = sandbox.run_id()
    assert sandbox.state(run_id) == "WAITING_APPROVAL"
    sandbox.decide_all()
    assert (sandbox.api.hits, sandbox.state(run_id)) == ([], "WAITING_APPROVAL")
    assert sandbox.cli("resume", run_id, "--json").code == 75  # the second call needs its own approval
    assert sandbox.api.applied == ["a"]
    assert sandbox.finish(run_id) == "SUCCEEDED"
    assert sandbox.api.applied == ["a", "b", "c"]


def test_resume_without_a_decision_stays_suspended(sandbox: Sandbox) -> None:
    sandbox.write(THREE)
    sandbox.run()
    assert sandbox.cli("resume", sandbox.run_id(), "--json").code == 75
    assert sandbox.api.hits == []


def test_expired_approval_is_denied(sandbox: Sandbox) -> None:
    sandbox.write(THREE)
    sandbox.short_approvals()
    sandbox.run()
    run_id = sandbox.run_id()
    sandbox.decide_all()
    sandbox.wait_for_expiry()
    sandbox.cli("resume", run_id, "--json")
    assert (sandbox.calls(run_id)[0]["state"], sandbox.api.applied) == ("DENIED", [])


@pytest.fixture
def agent(sandbox: Sandbox) -> tuple[Sandbox, str]:
    """An agent step that is suspended and approved."""
    sandbox.write(AGENT.format(url=sandbox.api.url))
    assert sandbox.run().code == 75
    sandbox.decide_all()
    return sandbox, sandbox.run_id()


def test_agent_step_resumes_in_a_new_process(agent: tuple[Sandbox, str]) -> None:
    box, run_id = agent
    row = box.rows("SELECT continuation, continuation_digest FROM step_attempts WHERE continuation IS NOT NULL")[0]
    assert hashlib.sha256(row["continuation"]).hexdigest() == row["continuation_digest"]
    assert box.cli("resume", run_id, "--json").code == 0
    assert box.api.applied == ["a"]
    assert [r[0] for r in box.rows("SELECT state FROM approvals")] == ["CONSUMED"]


def test_changed_continuation_is_refused(agent: tuple[Sandbox, str]) -> None:
    box, run_id = agent
    box.tamper("UPDATE step_attempts SET continuation = ? WHERE continuation IS NOT NULL", b'{"name": "z"}')
    assert box.cli("resume", run_id, "--json").code not in (0, 75)
    assert box.api.applied == []


def test_changed_action_does_not_use_the_approval(agent: tuple[Sandbox, str]) -> None:
    box, run_id = agent
    box.env["UNOP_TEST_ARG"] = "z"  # the runner resumes with a different argument
    assert box.cli("resume", run_id, "--json").code != 0
    assert box.api.applied == []
    assert not box.rows("SELECT 1 FROM approvals WHERE state = 'CONSUMED'")


@pytest.fixture
def three(sandbox: Sandbox) -> tuple[Sandbox, str]:
    sandbox.allow(post="allow")
    sandbox.write(THREE)
    run_id = sandbox.succeed()
    assert sandbox.api.applied == ["a", "b", "c"]
    return sandbox, run_id


def test_rollback_runs_named_undo_in_descending_applied_seq(three: tuple[Sandbox, str]) -> None:
    box, run_id = three
    assert box.cli("rollback", run_id, "--json").code == 0
    assert (box.api.deleted, box.state(run_id)) == (["c", "b", "a"], "ROLLED_BACK")
    originals = [c for c in box.calls(run_id) if c["undo_handler"] == "delete_item"]
    assert [c["state"] for c in originals] == ["UNDONE"] * 3
    sequence = [c["applied_seq"] for c in originals]
    assert sequence == sorted(set(sequence))


def test_tightened_policy_makes_undo_fail(three: tuple[Sandbox, str]) -> None:
    box, run_id = three
    box.allow(methods='"GET", "POST"')
    assert box.cli("rollback", run_id, "--json").code != 0
    assert box.api.deleted == []
    assert box.state(run_id) in ("ROLLBACK_FAILED", "NEEDS_OPERATOR")
    assert "UNDO_FAILED" in [c["state"] for c in box.calls(run_id)]


def test_step_failure_compensates_applied_calls(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(THREE.replace('    await create(ctx, "c")', '    raise RuntimeError("stop")').replace(
        '    await create(ctx, "b")', '    await create(ctx, "b")\n    raise RuntimeError("stop")'))
    assert sandbox.run().code not in (0, 75, 77)
    assert (sandbox.api.applied, sandbox.api.deleted) == (["a", "b"], ["b", "a"])
    assert sandbox.state(sandbox.run_id()) == "FAILED"


@pytest.mark.parametrize("loop", ['await ctx.request("api", "GET", "/v1/tick"); await asyncio.sleep(0.05)',
                                  "await asyncio.sleep(0.05)"], ids=["with_calls", "idle"])
def test_kill_stops_a_live_run_without_undo(sandbox: Sandbox, loop: str) -> None:
    sandbox.allow(post="allow")
    sandbox.write(f'import asyncio\n@wf.step("work")\nasync def work(ctx):\n    await create(ctx, "a")\n'
                  f"    while True:\n        {loop}\n")
    process = sandbox.popen()
    try:
        wait_until(lambda: sandbox.api.applied, process)
        run_id = sandbox.run_id()
        assert sandbox.cli("kill", run_id).code == 0
        assert process.wait(timeout=5) != 0
    finally:
        process.kill()
        process.communicate()
    assert (sandbox.state(run_id), sandbox.api.deleted) == ("FAILED", [])
