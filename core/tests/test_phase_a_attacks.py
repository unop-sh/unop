"""Attacks on V01_CONTRACT.md sections 3.7 to 3.11. Each test runs the real CLI in a private HOME."""

import sqlite3
import contextlib
import time
from typing import Any

import pytest
from support import SECRET, Crash, Sandbox, wait_until
from test_folder_wiring import CREATE, LOG, agent, hook, said, step
from test_run_control import CHILD

FLOW = '# [tool.unop.vars]\n# shared = "-s"\n# [tool.unop.subflows]\n# notify = "subflows/notify/workflow.py"\n'


def child(box: Sandbox, body: str, *, path: str = "/v1/*") -> None:
    file = box.work / "subflows/notify/workflow.py"
    file.parent.mkdir(parents=True, exist_ok=True)
    head = CHILD.partition("@wf.step")[0]
    file.write_text(head.format(url=box.api.url, methods='"GET", "POST", "DELETE"', path=path) + body)


SEND = '''
@wf.step("send")
async def send(ctx):
    return (await ctx.request("api", "POST", "/v1/items", undo="remove", json={"name": ctx.vars["team"]})).body
'''
MAIN = '\n@wf.main\nasync def main(ctx):\n    return await ctx.subflow("notify", team="x")\n'


def slow_posts(box: Sandbox, seconds: float) -> None:
    answer = box.api.answer

    def slow(method: str, *args: Any) -> Any:
        if method == "POST":
            time.sleep(seconds)
        return answer(method, *args)

    box.api.answer = slow  # type: ignore[method-assign]


# Confirmed defects.

def test_kill_is_final_after_a_pause(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE)
    sandbox.run(Crash("set_attempt", None, "RUNNING", "after"))
    run = sandbox.run_id()
    assert sandbox.cli("kill", run).code == 0
    sandbox.cli("pause", run)
    sandbox.cli("resume", run, "--json")
    assert (sandbox.state(run), sandbox.api.applied) == ("FAILED", [])


def test_refused_agent_call_stays_refused_after_a_resume(sandbox: Sandbox) -> None:
    code = ('try:\n        await ctx.agent.run("go")\n    except Exception:\n        pass\n'
            '    return (await create(ctx, "a")).body')
    agent(sandbox, step(code), extra=hook("agent.before", "raise SystemExit(2)"))
    sandbox.succeed()
    assert said(sandbox) == []


def test_parallel_subflows_keep_their_attempts_after_a_resume(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    child(sandbox, '''
import asyncio
@wf.step("first")
async def first(ctx):
    await asyncio.sleep(ctx.vars["wait"])

@wf.step("second")
async def second(ctx):
    await ctx.request("api", "POST", "/v1/items", undo="remove", json={"name": ctx.vars["team"]})
    await asyncio.sleep(3)
    return ctx.vars["team"]
''')
    sandbox.write('''
import asyncio
@wf.main
async def main(ctx):
    return await asyncio.gather(ctx.subflow("notify", team="x", wait=0.5), ctx.subflow("notify", team="y", wait=0))
''', extra=FLOW)
    process = sandbox.popen()
    wait_until(lambda: len(sandbox.api.applied) == 2, process)
    run = sandbox.run_id()
    sandbox.cli("pause", run)
    process.communicate(timeout=20)
    result = sandbox.cli("resume", run, "--json").json
    assert (result["state"], result.get("output")) == ("SUCCEEDED", ["x", "y"]), result
    assert sandbox.api.applied == ["y", "x"]


def test_failed_run_has_no_open_call_of_a_parallel_step(sandbox: Sandbox) -> None:
    slow_posts(sandbox, 1.5)
    sandbox.allow(post="allow")
    sandbox.write('''
import asyncio
@wf.step("slow")
async def slow(ctx):
    await create(ctx, "a")

@wf.step("bad")
async def bad(ctx):
    await asyncio.sleep(0.5)
    raise RuntimeError("no")

@wf.main
async def main(ctx):
    await asyncio.gather(slow(ctx), bad(ctx))
''')
    run = sandbox.run().json["run_id"]
    assert [row["state"] for row in sandbox.calls(run)][0] in ("APPLIED", "UNDONE", "UNKNOWN")


def test_pause_lets_a_sent_call_of_each_parallel_step_finish(sandbox: Sandbox) -> None:
    slow_posts(sandbox, 2)
    sandbox.allow(post="allow")
    sandbox.write('''
import asyncio
@wf.step("slow")
async def slow(ctx):
    return (await create(ctx, "a")).body

@wf.step("idle")
async def idle(ctx):
    await asyncio.sleep(3)

@wf.main
async def main(ctx):
    await asyncio.gather(slow(ctx), idle(ctx))
''')
    process = sandbox.popen()
    def sent() -> bool:
        with contextlib.suppress(sqlite3.OperationalError):  # the process creates the tables
            return bool(sandbox.rows("SELECT 1 FROM tool_calls WHERE state = 'DISPATCHED'"))
        return False

    wait_until(sent, process)
    run = sandbox.run_id()
    sandbox.cli("pause", run)
    process.communicate(timeout=20)
    assert sandbox.state(run) == "PAUSED" and [row["state"] for row in sandbox.calls(run)] == ["APPLIED"]


def test_subflow_can_have_a_variable_with_the_name_name(sandbox: Sandbox) -> None:
    child(sandbox, '@wf.step("one")\nasync def one(ctx):\n    return ctx.vars["name"]\n')
    sandbox.write('\n@wf.main\nasync def main(ctx):\n    return await ctx.subflow("notify", name="x")\n', extra=FLOW)
    assert sandbox.run().json.get("output") == "x"


def test_after_hook_is_not_lost_in_a_crash(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE, extra=hook("call.after", LOG))
    sandbox.run(Crash("set_call", "DISPATCHED", "APPLIED", "after"))
    assert sandbox.finish(sandbox.run_id()) == "SUCCEEDED"
    assert (sandbox.work / "hooks.log").exists()


def test_run_hook_of_a_subflow_is_not_silently_ignored(sandbox: Sandbox) -> None:
    child(sandbox, SEND)
    file = sandbox.work / "subflows/notify/workflow.py"
    guard = hook("run.start", "raise SystemExit(2)")
    file.write_text(file.read_text().replace("# ///\nfrom", f"{guard}# ///\nfrom", 1))
    sandbox.allow(post="allow")
    sandbox.write(MAIN, extra=FLOW, accept=False)
    for command in ("run", "check"):
        result = sandbox.cli(command, str(sandbox.workflow))
        assert result.code == 1 and "run.start" in result.err and "Traceback" not in result.err


def test_changed_hook_script_needs_acceptance(sandbox: Sandbox) -> None:
    script = sandbox.work / "check.sh"
    script.write_text("exit 0\n")
    sandbox.policy.unlink()
    sandbox.write('@wf.step("one")\nasync def one(ctx):\n    return 1\n',
                  extra='# [[tool.unop.hooks]]\n# on = "step.before"\n# command = ["/bin/sh", "check.sh"]\n')
    assert sandbox.run().json["state"] == "SUCCEEDED"
    script.write_text("exit 2\n")
    assert sandbox.run().code == 77


# Invariants that hold.

def test_hook_refuses_on_the_native_runner_path(sandbox: Sandbox) -> None:
    sandbox.write('''
from runners import SuspendingRunner
wf.runner = SuspendingRunner()
@wf.tool(undo="delete_item")
async def create_item(ctx, name: str) -> str:
    open("made", "w").close()
    return name
''' + step('return await ctx.agent.run("go", tools=["create_item"])'), extra=hook("call.before", "raise SystemExit(2)", "create_item"))
    result = sandbox.run().json
    assert result["state"] == "FAILED" and not (sandbox.work / "made").exists()
    assert sandbox.rows("SELECT 1 FROM approvals") == []


def test_step_connections_restrict_in_a_subflow(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    child(sandbox, SEND.replace('"send")', '"send", connections=[])'))
    sandbox.write(MAIN, extra=FLOW)
    assert sandbox.run().json["state"] == "FAILED" and sandbox.api.applied == []


@pytest.mark.parametrize("old, new", [("PLANNED", "DISPATCHED"), ("DISPATCHED", "APPLIED")])
def test_subflow_call_survives_a_crash_and_is_undone_one_time(sandbox: Sandbox, old: str, new: str) -> None:
    sandbox.allow(post="allow")
    child(sandbox, SEND)
    sandbox.write(MAIN, extra=FLOW)
    sandbox.run(Crash("set_call", old, new, "after"))
    run = sandbox.run_id()
    assert sandbox.finish(run) == "SUCCEEDED" and sandbox.api.applied == ["x"]
    sandbox.cli("rollback", run, "--json", crash=Crash("set_call", "APPLIED", "UNDOING", "after"))
    assert sandbox.cli("rollback", run, "--json").json["state"] == "ROLLED_BACK"
    assert sandbox.api.deleted == ["x-x"]


def test_secret_of_a_subflow_is_not_visible(sandbox: Sandbox) -> None:
    child(sandbox, '@wf.step("leak")\nasync def leak(ctx):\n'
                   '    return (await ctx.request("api", "GET", "/v1/items")).body\n')
    events = ("call.before", "call.after", "step.after", "run.end")
    sandbox.write('\n@wf.step("shout")\nasync def shout(ctx, text):\n    raise RuntimeError(text)\n'
                  '\n@wf.main\nasync def main(ctx):\n    import os\n    await ctx.subflow("notify")\n'
                  '    await shout(ctx, os.environ["UNOP_TEST_TOKEN"])\n',
                  extra="".join(hook(event, LOG) for event in events) + FLOW)
    result = sandbox.run()
    assert result.json["state"] == "FAILED"
    places = [result.out, result.err, (sandbox.work / "hooks.log").read_text(), sandbox.db.read_bytes().decode(errors="replace"),
              sandbox.db.with_name("journal.db-wal").read_bytes().decode(errors="replace")]
    assert not [index for index, text in enumerate(places) if SECRET in text]


def test_fork_from_a_subflow_step(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    child(sandbox, '@wf.step("pre")\nasync def pre(ctx):\n    return 1\n' + SEND)
    sandbox.write(MAIN, extra=FLOW)
    run = sandbox.run().json["run_id"]
    fork = sandbox.cli("replay", run, "--mode", "fork", "--from", "notify/send", "--json").json
    assert fork["state"] == "SUCCEEDED" and sandbox.api.applied == ["x", "x"]
    assert sandbox.cli("replay", fork["run_id"], "--mode", "verify", "--json").json["result"] == "MATCH"
