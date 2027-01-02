"""unop logs and unop runs: they read the journal, without a daemon and without the workflow file."""

import json
import subprocess
import sys
import time
from typing import Any

import pytest
from support import SECRET, Sandbox

BODY = """
wf.runner = __import__("runners").SteeredRunner()

@wf.tool(risk="mutate", undo="delete_item")
async def create_item(ctx, name: str):
    return {"id": name}

@wf.step("work")
async def work(ctx):
    return await ctx.agent.run("first", tools=["create_item"])
"""


@pytest.fixture
def waiting(sandbox: Sandbox) -> str:
    sandbox.env["UNOP_TEST_PROMPTS"] = str(sandbox.work / "agent.jsonl")
    sandbox.write(BODY)
    assert sandbox.run().code == 75
    return sandbox.run_id()


def follow(sandbox: Sandbox, run_id: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen([sys.executable, "-m", "unop.cli", "logs", run_id, "-f", *args], cwd=sandbox.work, env=sandbox.env,
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def events(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines()]


def test_jsonl_has_each_event_in_order(sandbox: Sandbox, waiting: str) -> None:
    result = sandbox.cli("logs", waiting, "--jsonl")
    rows = events(result.out)
    assert result.code == 0 and result.err == ""
    assert [(row["seq"], row["type"]) for row in rows] == [
        tuple(row) for row in sandbox.rows("SELECT seq, type FROM events ORDER BY seq")]
    wait = next(row for row in rows if row["type"] == "call.WAITING_APPROVAL")
    assert (wait["run_id"], wait["step"], wait["request"]["target"]) == (waiting, "work", "create_item") and wait["approval"]


def test_after_continues_without_a_gap_or_a_repeat(sandbox: Sandbox, waiting: str) -> None:
    rows = events(sandbox.cli("logs", waiting, "--jsonl").out)
    middle = rows[len(rows) // 2]["seq"]
    assert events(sandbox.cli("logs", waiting, "--jsonl", "--after", str(middle)).out) == [row for row in rows if row["seq"] > middle]
    assert sandbox.cli("logs", waiting, "--after", str(rows[-1]["seq"])).out == ""


def test_runs_shows_a_denial_at_once_and_logs_show_the_arguments(sandbox: Sandbox, waiting: str) -> None:
    def state() -> tuple[str, Any]:
        [row] = json.loads(sandbox.cli("runs", "--json").out)
        assert row["state"] == "WAITING_APPROVAL"
        return sandbox.cli("runs").out.splitlines()[1].split()[1], row["decision"]
    assert state() == ("WAITING_APPROVAL", None)
    assert len([line for line in sandbox.cli("logs", waiting).out.splitlines() if "  name=" in line]) == 1  # the call.PLANNED of the tool
    [approval] = sandbox.rows("SELECT approval_id FROM approvals")
    assert sandbox.cli("approve", approval["approval_id"], "--deny").code == 0
    assert state() == ("DENIED", "DENIED")
    sandbox.cli("resume", waiting)
    [row] = json.loads(sandbox.cli("runs", "--json").out)
    assert row["state"] != "WAITING_APPROVAL" and row["decision"] is None


def test_an_error_outside_a_step_is_in_the_logs_without_the_value(sandbox: Sandbox) -> None:
    sandbox.write('''
from pydantic import BaseModel
class Brief(BaseModel):
    audience: str
@wf.main
async def main(ctx):
    Brief.model_validate({"audience": ["private-text"]})
''')
    assert sandbox.run().code == 1
    run_id = sandbox.run_id()
    shown = sandbox.cli("logs", run_id)
    assert "ValidationError: audience: Input should be a valid string" in shown.out and "private-text" not in shown.out
    assert json.loads(sandbox.cli("logs", run_id, "--jsonl").out.splitlines()[-1])["error"].startswith("ValidationError: audience")
    assert sandbox.cli("verify-log", run_id).code == 0


def test_follow_waits_for_the_approval_and_stops_at_the_end(sandbox: Sandbox, waiting: str) -> None:
    process = follow(sandbox, waiting, "--jsonl")
    try:
        assert process.stdout and json.loads(process.stdout.readline())["type"] == "run.RUNNING"  # not after the end
        time.sleep(1)
        assert process.poll() is None  # WAITING_APPROVAL is not an end
        assert sandbox.finish(waiting) == "SUCCEEDED"
        out, err = process.communicate(timeout=20)
        assert process.returncode == 0 and err == "" and events(out)[-1]["type"] == "run.SUCCEEDED"
    finally:
        process.kill()
        process.wait()
    quiet = subprocess.run([sys.executable, "-m", "unop.cli", "logs", waiting, "-f"], cwd=sandbox.work, env=sandbox.env,
                           stdout=subprocess.DEVNULL, timeout=20)
    assert quiet.returncode == 0
    assert sandbox.cli("logs", waiting, "-f").code == 0  # the run is at its end: no wait


def test_a_closed_pipe_and_ctrl_c_give_no_traceback(sandbox: Sandbox, waiting: str) -> None:
    done = subprocess.run(["/bin/sh", "-c", f"'{sys.executable}' -m unop.cli logs {waiting} -f --jsonl | head -1"],
                          cwd=sandbox.work, env=sandbox.env, capture_output=True, text=True, timeout=30)
    assert len(events(done.stdout)) == 1 and "Traceback" not in done.stderr
    code = ("import signal, sys, unop.cli as cli\nsignal.signal(signal.SIGINT, signal.default_int_handler)\n"
            "signal.signal(signal.SIGALRM, lambda *_: signal.raise_signal(signal.SIGINT))\nsignal.alarm(2)\n"
            f"sys.exit(cli.main(['logs', '{waiting}', '-f']))")
    done = subprocess.run([sys.executable, "-c", code], cwd=sandbox.work, env=sandbox.env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 130 and done.stderr == ""


def test_secrets_and_control_characters_are_not_printed(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    await ctx.request("api", "GET", "/v1/x")\n'
                  f'    raise ValueError("bad \\x1b[31m {SECRET}")\n')
    assert sandbox.run().code == 1
    run_id = sandbox.run_id()
    # A row that has a secret, as from a version with a defect: the command removes it again.
    sandbox.tamper("INSERT INTO events (run_id, type, payload, at) VALUES (?, 'run.steer', ?, 1)", run_id,
                   json.dumps({"message": f"use {SECRET}", "actor": "uid:1"}))
    for flags in ([], ["--jsonl"]):
        text = sandbox.cli("logs", run_id, *flags).out
        assert SECRET not in text and json.dumps(SECRET)[1:-1] not in text and "\x1b" not in text
        assert text.count("[REDACTED]") >= 2 and "ValueError: bad" in text


def test_logs_do_not_need_the_workflow_file(sandbox: Sandbox, waiting: str) -> None:
    sandbox.workflow.unlink()
    assert "run.RUNNING" in sandbox.cli("logs", waiting).out
    assert waiting in sandbox.cli("runs").out


def test_runs(sandbox: Sandbox, waiting: str) -> None:
    [row] = json.loads(sandbox.cli("runs", "--json").out)
    assert row.pop("created_at") == row.pop("started_at") > 1e9
    assert row == {"run_id": waiting, "workflow_id": "sample", "state": "WAITING_APPROVAL", "pending_approvals": 1} | dict.fromkeys(
        ("ended_at", "duration_ms", "wait_ms", "exec_ms", "decision", "input_tokens", "output_tokens", "reported_model"))
    sandbox.finish(waiting)
    sandbox.run()
    rows = json.loads(sandbox.cli("runs", "--json").out)
    assert [(row["state"], row["pending_approvals"]) for row in rows] == [("WAITING_APPROVAL", 1), ("SUCCEEDED", 0)]  # newest first
    assert len(json.loads(sandbox.cli("runs", "--json", "--limit", "1").out)) == 1
    assert sandbox.cli("kill", rows[0]["run_id"]).code == 0
    assert json.loads(sandbox.cli("runs", "--json").out)[0]["pending_approvals"] == 0
    assert "SUCCEEDED" in sandbox.cli("runs").out


@pytest.mark.parametrize("args, message", [
    (["logs", "absent"], "run absent does not exist. 'unop runs' lists the runs of this directory"), (["runs", "--limit", "0"], "--limit must be 1 or more")])
def test_wrong_arguments(sandbox: Sandbox, waiting: str, args: list[str], message: str) -> None:
    result = sandbox.cli(*args)
    assert result.code == 1 and result.err == f"unop: {message}\n"


def test_no_journal(sandbox: Sandbox) -> None:
    for args in (["runs"], ["logs", "x"]):
        result = sandbox.cli(*args)
        assert result.code == 1 and "no journal" in result.err
    assert not sandbox.db.parent.exists()


def test_only_the_failure_has_the_error(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    raise ValueError("full disk")\n')
    run = sandbox.run().json["run_id"]
    rows = [json.loads(line) for line in sandbox.cli("logs", run, "--jsonl").out.splitlines()]
    assert {row["type"] for row in rows if row["error"]} == {"attempt.ABORTING", "attempt.FAILED_CLEAN", "run.FAILED"}
