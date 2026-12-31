"""V01_CONTRACT.md sections 3.10 (subflows, workspace file, backoff) and 3.11 (pause, kill all, re-arm)."""

import json
import subprocess
from pathlib import Path

import pytest
from support import Sandbox, wait_until

SLOW = '''
@wf.step("first")
async def first(ctx):
    import asyncio
    await create(ctx, "a")
    await asyncio.sleep(3)
    return (await create(ctx, "b")).body
'''


def started(box: Sandbox) -> tuple[subprocess.Popen[str], str]:
    box.allow(post="allow")
    box.write(SLOW)
    process = box.popen()
    wait_until(lambda: box.api.applied == ["a"], process)
    wait_until(lambda: box.rows("SELECT 1 FROM tool_calls WHERE state = 'APPLIED'"), process)
    return process, box.run_id()


def test_pause_and_resume(sandbox: Sandbox) -> None:
    process, run = started(sandbox)
    assert sandbox.cli("pause", run).code == 0
    out, _ = process.communicate(timeout=20)
    assert (process.returncode, json.loads(out)["state"]) == (75, "PAUSED")
    assert sandbox.api.applied == ["a"]
    assert sandbox.cli("pause", run).code == 1
    assert sandbox.cli("resume", run, "--json").json["state"] == "SUCCEEDED"
    assert sandbox.api.applied == ["a", "b"]


def test_paused_run_can_be_rolled_back(sandbox: Sandbox) -> None:
    process, run = started(sandbox)
    sandbox.cli("pause", run)
    process.communicate(timeout=20)
    assert sandbox.cli("rollback", run, "--json").json["state"] == "ROLLED_BACK"
    assert sandbox.api.deleted == ["a"]


def test_kill_all_blocks_new_runs_until_rearm(sandbox: Sandbox) -> None:
    process, run = started(sandbox)
    assert sandbox.cli("kill").code == 1
    assert sandbox.cli("kill", "--all").out.startswith("1 runs closed")
    out, _ = process.communicate(timeout=20)
    assert json.loads(out)["state"] == "FAILED" and sandbox.api.applied == ["a"]
    refused = sandbox.run()
    assert refused.code == 1 and "rearm" in refused.err
    assert sandbox.cli("rollback", run, "--json").json["state"] == "ROLLED_BACK"
    assert sandbox.cli("rearm").code == 0
    assert sandbox.run().json["state"] == "SUCCEEDED"


def test_kill_all_closes_a_suspended_run(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("one")\nasync def one(ctx):\n    return (await create(ctx, "a")).body\n')
    run = sandbox.run().json["run_id"]
    sandbox.cli("kill", "--all")
    sandbox.decide_all()
    assert sandbox.cli("resume", run, "--json").code == 1
    sandbox.cli("rearm")
    assert sandbox.cli("resume", run, "--json").json["state"] == "FAILED"
    assert sandbox.api.applied == []


def test_backoff_doubles(sandbox: Sandbox) -> None:
    sandbox.write('''
import time
AT = []
@wf.step("flaky", retries=2, backoff_s=0.3)
async def flaky(ctx):
    AT.append(time.monotonic())
    if len(AT) < 3:
        raise RuntimeError("again")
    return [AT[1] - AT[0], AT[2] - AT[1]]
''')
    first, second = sandbox.run().json["output"]
    assert 0.3 <= first < 0.6 <= second


CHILD = '''# /// script
# [tool.unop]
# name = "notify"
# vars = {{ team = "child", level = "low" }}
# [tool.unop.connections.api]
# base_url = "{url}"
# methods = [{methods}]
# paths = ["{path}"]
# secret_ref = "env://UNOP_TEST_TOKEN"
# ///
from unop import Workflow
wf = Workflow()

@wf.undo("remove")
async def remove(ctx, data):
    await ctx.request("api", "DELETE", "/v1/items/" + data["id"] + "-" + ctx.vars["team"], irreversible=True)

@wf.step("send")
async def send(ctx):
    name = ctx.vars["team"] + ctx.vars["shared"]
    await ctx.request("api", "POST", "/v1/items", undo="remove", json={{"name": name}})
    {tail}
    return name
'''
PARENT = '''
@wf.main
async def main(ctx):
    one = await ctx.subflow("notify", team="x")
    two = await ctx.subflow("notify")
    return [one, two]
'''


def flows(box: Sandbox, body: str = PARENT, methods: str = '"POST", "DELETE"', path: str = "/v1/*", tail: str = "pass") -> Path:
    child = box.work / "subflows/notify/workflow.py"
    child.parent.mkdir(parents=True, exist_ok=True)
    child.write_text(CHILD.format(url=box.api.url, methods=methods, path=path, tail=tail))
    extra = '# [tool.unop.vars]\n# shared = "-s"\n# [tool.unop.subflows]\n# notify = "subflows/notify/workflow.py"\n'
    box.write(body, extra=extra)
    return child


def test_subflow_runs_in_the_same_run_and_is_undone(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    flows(sandbox)
    result = sandbox.run().json
    assert result["output"] == ["x-s", "child-s"]
    assert len(sandbox.rows("SELECT 1 FROM runs")) == 1
    assert [row["step_id"] for row in sandbox.rows("SELECT step_id FROM step_attempts")] == ["notify/send"] * 2
    assert sandbox.cli("replay", result["run_id"], "--mode", "verify", "--json").json["result"] == "MATCH"
    assert sandbox.cli("rollback", result["run_id"], "--json").json["state"] == "ROLLED_BACK"
    assert sandbox.api.deleted == ["child-s-child", "x-s-x"]  # newest first, each with its own vars


def test_subflow_waits_for_an_approval(sandbox: Sandbox) -> None:
    flows(sandbox)
    assert sandbox.run().json["state"] == "WAITING_APPROVAL"
    assert sandbox.finish(sandbox.run_id()) == "SUCCEEDED"
    assert sandbox.api.applied == ["x-s", "child-s"]


def test_failed_subflow_step_is_undone(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    flows(sandbox, tail='raise RuntimeError("no")')
    assert sandbox.run().json["state"] == "FAILED"
    assert sandbox.api.deleted == ["x-s-x"]


@pytest.mark.parametrize("operator, parent, child", [
    ('"GET"', '"GET", "POST"', '"POST"'), ('"POST"', '"GET"', '"POST"'), ('"POST"', '"POST"', '"GET"')])
def test_subflow_authority_is_the_intersection(sandbox: Sandbox, operator: str, parent: str, child: str) -> None:
    sandbox.allow(post="allow", methods=operator)
    flows(sandbox, methods=child)
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace('"GET", "POST", "DELETE"', parent))
    sandbox.accept()
    assert sandbox.run().json["state"] == "FAILED"
    assert sandbox.api.applied == []


def test_changed_subflow_needs_acceptance_and_is_stale(sandbox: Sandbox) -> None:
    child = flows(sandbox)
    run = sandbox.succeed()
    sandbox.policy.unlink()
    child.write_text(child.read_text() + "\n# changed\n")
    assert sandbox.cli("replay", run, "--json").json["component"] == "config"
    assert sandbox.run().code == 77


def test_check_shows_the_subflow(sandbox: Sandbox) -> None:
    flows(sandbox, methods='"GET"')
    result = sandbox.cli("check", str(sandbox.workflow))
    assert "Subflow notify" in result.out and "notify: send: " in result.out and result.code == 1


@pytest.mark.parametrize("target", ["../out.py", "/etc/hosts", "workflow.py"])
def test_subflow_must_be_below_and_not_a_cycle(sandbox: Sandbox, target: str) -> None:
    sandbox.write("", extra=f'# [tool.unop.subflows]\n# bad = "{target}"\n', accept=False)
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 1 and "subflow bad" in result.err and "Traceback" not in result.err


VARS = '@wf.step("one")\nasync def one(ctx):\n    return [ctx.vars.get("team"), ctx.vars.get("region")]\n'


def test_workspace_file_gives_values_and_restricts(sandbox: Sandbox) -> None:
    (sandbox.home.parent / "workspace.toml").write_text('[vars]\nteam = "wide"\nregion = "eu"\n')
    sandbox.write(VARS, extra='# [tool.unop.vars]\n# team = "narrow"\n')
    assert sandbox.run().json["output"] == ["narrow", "eu"]
    (sandbox.home.parent / "workspace.toml").write_text("tools = []\n[connections]\n")
    sandbox.allow(post="allow")
    sandbox.write('@wf.step("one")\nasync def one(ctx):\n    return (await create(ctx, "a")).body\n')
    assert sandbox.run().json["state"] == "FAILED"
    assert sandbox.api.applied == []


def test_workspace_file_search_stops_at_a_repository(sandbox: Sandbox) -> None:
    (sandbox.home.parent / "workspace.toml").write_text('[vars]\nregion = "eu"\n')
    (sandbox.work / ".git").mkdir()
    sandbox.write(VARS)
    assert sandbox.run().json["output"] == [None, None]
