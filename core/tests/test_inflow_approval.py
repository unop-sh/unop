"""ctx.approve and the receipts of approval drivers: V01_CONTRACT.md sections 3.7 and 3.25."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from support import SECRET, Crash, Sandbox

PLUGIN = '''
import os
from pathlib import Path
HOME = Path(os.environ["HOME"])
class Gate:
    """The file with the name of the gate has its answer. Each start and each question goes into a log."""
    def __init__(self, tag="none"):
        self.tag = tag
        self.log("start")
    def log(self, word):
        with (HOME / "gates.log").open("a") as file:
            file.write(f"{word} {type(self).__name__.lower()} {self.tag}\\n")
    async def ask(self, action):
        self.log("ask")
        file = HOME / type(self).__name__.lower()
        return {"yes": True, "no": False}[file.read_text()] if file.exists() else None
class One(Gate): pass
class Two(Gate): pass
class Proof(Gate):
    def receipt(self, digest):
        text = (HOME / "receipt").read_text()
        if text == "fail": raise RuntimeError("no evidence")
        return None if text == "none" else 7 if text == "number" else text.replace("DIGEST", digest)
'''
ASK = '''
@wf.step("gate")
async def gate(ctx) -> bool:
    return await ctx.approve("Restart web-1?")
'''
ADDED = ASK.replace('web-1?"', 'web-1?", driver="two"')
THEN_POST = '''
@wf.step("gate")
async def gate(ctx):
    if not await ctx.approve("Create it?"):
        return "stopped"
    return (await create(ctx, "a")).body
'''


@pytest.fixture
def box(sandbox: Sandbox) -> Sandbox:
    for name in ("One", "Two", "Proof"):
        folder = sandbox.home / ".config/unop/plugins" / name.lower()
        folder.mkdir(parents=True)
        (folder / f"gate_{name.lower()}.py").write_text(PLUGIN)
        (folder / "plugin.toml").write_text(f'[plugin]\nprovides = ["approval:{name.lower()}"]\nentrypoint = "gate_{name.lower()}:{name}"\n')
    return sandbox


def answer(box: Sandbox, **answers: str) -> None:
    for name, text in answers.items():
        (box.home / name).write_text(text)


def operator(box: Sandbox, keys: str) -> None:
    box.policy.write_text(keys + "\n" + box.policy.read_text())


def log(box: Sandbox, word: str) -> list[str]:
    path = box.home / "gates.log"
    return [line.split(" ", 1)[1] for line in path.read_text().splitlines() if line.startswith(word)] if path.exists() else []


def questions(box: Sandbox) -> list[Any]:
    return box.rows("SELECT c.*, p.state AS approval, p.action_digest, p.approval_id, p.actor FROM tool_calls c LEFT JOIN approvals p USING (call_id)"
                    " WHERE c.request LIKE '%ctx.approve%' ORDER BY c.rowid")


def suspended(box: Sandbox) -> tuple[str, dict[str, Any]]:
    result = box.run()
    assert result.code == 75, result.out + result.err
    return box.run_id(), result.json["approvals"][0]


# Suspend, resume, and replay.


def test_suspend_grant_resume_and_replay(box: Sandbox) -> None:
    box.write(ASK)
    run_id, approval = suspended(box)
    assert approval["request"] == {"connection": "ctx.approve", "op": "APPROVE", "target": "gate", "args": {"reason": "Restart web-1?"}, "secret_ref": None}
    assert json.loads(box.cli("runs", "--json").out)[0]["pending_approvals"] == 1
    assert box.cli("resume", run_id, "--json").code == 75
    box.decide_all()
    done = box.cli("resume", run_id, "--json")
    assert done.code == 0 and done.json["output"] is True and "APPROVED" in [row["status"] for row in done.json["trace"]]
    [row] = questions(box)
    assert (row["state"], row["approval"], row["risk"], json.loads(row["response"])["body"]) == ("APPLIED", "CONSUMED", "read", True)
    assert re.fullmatch("[0-9a-f]{64}", row["action_digest"])
    types = [event["type"] for event in box.rows("SELECT type FROM events ORDER BY seq")]
    assert [kind for kind in types if kind.startswith(("call.", "approval."))] == ["call.PLANNED", "call.WAITING_APPROVAL", "approval.GRANTED", "call.APPLIED"]
    assert box.cli("verify-log", run_id).code == 0 and "APPROVE gate" in box.cli("logs", run_id).out
    assert box.cli("replay", run_id, "--json").json["result"] == "HIT"
    assert box.cli("replay", run_id, "--mode", "verify", "--json").json["result"] == "MATCH"
    rolled = box.cli("rollback", run_id, "--json")
    assert rolled.json["state"] == "ROLLED_BACK" and "IRREVERSIBLE" not in rolled.out


@pytest.mark.parametrize("text, code, posts", [("y", 0, 1), ("n", 1, 0)])
def test_a_second_person_answers_while_the_question_waits(box: Sandbox, text: str, code: int, posts: int) -> None:
    """The run shows its open approval, and the no of the person at the question wins over a grant from outside."""
    parent, child = pytest.importorskip("pty", exc_type=ImportError).openpty()
    box.write('''
@wf.step("make")
async def make(ctx):
    return (await create(ctx, "a")).body
''')
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "run", str(box.workflow), "--json"], cwd=box.work, env=box.env,
                               stdin=child, stdout=subprocess.DEVNULL, stderr=child, start_new_session=True)
    try:
        shown = b""
        while b"Approve?" not in shown:
            shown += os.read(parent, 4096)
        [row] = json.loads(box.cli("runs", "--json").out)
        assert (row["state"], row["pending_approvals"]) == ("RUNNING", 1)
        assert "If it shows a question, answer it there" in box.cli("resume", row["run_id"]).err
        [approval] = box.rows("SELECT approval_id FROM approvals")
        granted = box.cli("approve", approval["approval_id"])
        assert granted.out == "granted\n" and "still waits at this question" in granted.err
        os.write(parent, text.encode() + b"\n")
        assert process.wait(30) == code
    finally:
        process.kill()
        process.wait()
        os.close(parent)
        os.close(child)
    assert [hit.method for hit in box.api.hits].count("POST") == posts
    assert box.cli("verify-log", box.run_id()).code == 0


def test_the_next_hint_of_a_question(box: Sandbox) -> None:
    box.write(ASK)
    assert re.search(r"unop approve ap-\w+ && unop resume ", box.cli("run", str(box.workflow)).out)


def test_denial_is_false_on_resume_replay_and_retry(box: Sandbox) -> None:
    box.write('''
@wf.step("gate", retries=1)
async def gate(ctx) -> str:
    answer = await ctx.approve("Go?")
    if not ctx.output_path("again").exists():
        ctx.output_path("again").touch()
        raise RuntimeError("the first attempt fails")
    await ctx.approve("Sure?")
    return str(answer)
''')
    run_id, _ = suspended(box)
    box.decide_all("--deny")
    assert box.cli("resume", run_id, "--json").code == 75  # the retry asks only the second question
    assert [(row["state"], row["approval"]) for row in questions(box)] == [("DENIED", "DENIED"), ("DENIED", None), ("WAITING_APPROVAL", "PENDING")]
    box.decide_all("--deny")
    done = box.cli("resume", run_id, "--json")
    assert done.code == 0 and done.json["output"] == "False"
    assert box.cli("replay", run_id, "--mode", "verify", "--json").json["result"] == "MATCH"
    assert box.cli("verify-log", run_id).code == 0


def test_a_retry_asks_again_after_a_grant(box: Sandbox) -> None:
    box.write('@wf.step("gate", retries=1)\nasync def gate(ctx):\n    await ctx.approve("Go?")\n    raise RuntimeError("x")\n')
    run_id, _ = suspended(box)
    box.decide_all()
    assert box.cli("resume", run_id, "--json").code == 75
    assert [row["state"] for row in questions(box)] == ["APPLIED", "WAITING_APPROVAL"]


def test_an_expired_question_is_false(box: Sandbox) -> None:
    box.write(ASK)
    box.short_approvals()
    run_id, _ = suspended(box)
    box.decide_all()
    box.wait_for_expiry()
    done = box.cli("resume", run_id, "--json")
    assert done.code == 0 and done.json["output"] is False and questions(box)[0]["approval"] == "EXPIRED"


@pytest.mark.parametrize("change", ['"Restart " + ctx.vars_text', '"Restart web-1?", driver="two"'])
def test_a_changed_question_after_a_resume_is_refused(box: Sandbox, change: str) -> None:
    box.write('import pathlib\n@wf.step("gate")\nasync def gate(ctx):\n    if pathlib.Path("changed").exists():\n'
              f'        return await ctx.approve({change.replace("ctx.vars_text", repr("db-1?"))})\n    return await ctx.approve("Restart web-1?")\n')
    run_id, _ = suspended(box)
    box.decide_all()
    answer(box, two="yes")
    (box.work / "changed").touch()
    done = box.cli("resume", run_id, "--json")
    assert done.code == 1 and "changed after a resume" in done.json["error"] and [row["state"] for row in questions(box)] == ["CANCELLED"]


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_crash_after_the_grant_does_not_ask_again(box: Sandbox, when: str) -> None:
    operator(box, 'approval = "one"')
    answer(box, one="yes")
    box.write(ASK)
    assert box.run(Crash("set_call", "WAITING_APPROVAL", "APPLIED", when)).code != 0
    (box.home / "one").unlink()
    done = box.cli("resume", box.run_id(), "--json")
    assert done.code == 0 and done.json["output"] is True and log(box, "ask") == ["one none"]


# A grant permits nothing else, and a driver can only add.


def test_a_grant_does_not_permit_a_request(box: Sandbox) -> None:
    box.write(THEN_POST)
    run_id, _ = suspended(box)
    box.decide_all()
    again = box.cli("resume", run_id, "--json")
    assert again.code == 75 and again.json["approvals"][0]["request"]["op"] == "POST" and box.api.applied == []
    box.decide_all("--deny")
    assert box.cli("resume", run_id, "--json").code == 1 and box.api.applied == []


def test_only_resume_can_grant_a_question_with_an_added_driver(box: Sandbox) -> None:
    box.write(ADDED)
    result = box.cli("run", str(box.workflow))
    assert result.code == 75 and "unop approve" not in result.out and "unop resume" in result.out
    approval = questions(box)[0]["approval_id"]
    refused = box.cli("approve", approval)
    assert refused.code == 1 and "unop resume" in refused.err and '"two"' in refused.err
    assert questions(box)[0]["approval"] == "PENDING"
    assert box.cli("approve", approval, "--deny").code == 0
    assert box.cli("resume", box.run_id(), "--json").json["output"] is False
    assert log(box, "ask") == []


@pytest.mark.parametrize(("one", "two", "code", "output"), [
    ("yes", "yes", 0, True), ("yes", "no", 0, False), ("no", "yes", 0, False), ("", "yes", 75, None), ("yes", "", 75, None)])
def test_each_gate_must_grant(box: Sandbox, one: str, two: str, code: int, output: bool | None) -> None:
    operator(box, 'approval = "one"')
    answer(box, **{name: text for name, text in (("one", one), ("two", two)) if text})
    box.write(ADDED)
    done = box.run()
    assert done.code == code and done.json.get("output") is output
    assert log(box, "ask") == (["one none", "two none"] if one == "yes" else ["one none"])
    if code == 0:
        assert questions(box)[0]["actor"] == ("one+two" if one == "yes" else "one")  # only the drivers that decided


def test_an_added_driver_does_not_replace_the_terminal(box: Sandbox) -> None:
    answer(box, two="yes")
    box.write(ADDED)
    assert box.run().code == 75 and log(box, "ask") == []


def test_an_added_driver_does_not_change_later_approvals(box: Sandbox) -> None:
    operator(box, 'approval = "one"')
    answer(box, one="yes", two="yes")
    box.write(THEN_POST.replace('it?"', 'it?", driver="two"'))
    assert box.run().code == 0 and box.api.applied == ["a"]
    assert log(box, "ask") == ["one none", "two none", "one none"]
    assert [row["actor"] for row in box.rows("SELECT actor FROM approvals ORDER BY rowid")] == ["one+two", "one"]


def test_the_driver_of_the_operator_is_asked_one_time(box: Sandbox) -> None:
    operator(box, 'approval = "two"')
    answer(box, two="yes")
    box.write(ADDED)
    assert box.run().json["output"] is True and log(box, "ask") == ["two none"]


@pytest.mark.parametrize("approval", ["one", "two"])
def test_the_author_cannot_set_an_approval_driver(box: Sandbox, approval: str) -> None:
    operator(box, f'approval = "{approval}"')
    box.policy.write_text(box.policy.read_text() + '[plugins.one]\ntag = "operator"\n')
    answer(box, one="yes", two="yes")
    box.write(ADDED, extra='# [tool.unop.plugins.one]\n# tag = "author"\n# [tool.unop.plugins.two]\n# tag = "author"\n')
    assert box.run().code == 0
    assert log(box, "ask") == (["one operator", "two none"] if approval == "one" else ["two none"])


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_an_unknown_driver_is_an_error_before_a_question(box: Sandbox, flags: tuple[str, ...]) -> None:
    operator(box, 'approval = "one"')
    box.write(ADDED.replace('"two"', '"absent"'))
    done = box.cli("run", str(box.workflow), "--json", *flags)
    assert done.code == 1 and "no installed plugin provides approval:absent" in done.json["error"] and log(box, "ask") == []
    checked = box.cli("check", str(box.workflow))
    assert checked.code == 1 and "gate: no installed plugin provides approval:absent" in checked.out


# Dry run, plan, and text.


def test_dry_run_starts_no_driver(box: Sandbox) -> None:
    box.write(ADDED)
    done = box.cli("run", str(box.workflow), "--json", "--dry-run")
    assert done.code == 0 and done.json["output"] is True and log(box, "start") == [] and not box.db.exists()
    assert [row["status"] for row in done.json["trace"]] == ["WOULD_ASK"] and "Restart web-1?" in done.json["trace"][0]["detail"]


def test_the_plan_shows_each_question(box: Sandbox) -> None:
    box.write('@wf.step("a")\nasync def a(ctx, host="x"):\n    await ctx.approve(f"Restart {host}?\\n")\n    await ctx.approve(reason="b", driver="two")\n')
    checked = box.cli("check", str(box.workflow), "--json")
    assert checked.code == 0 and checked.json["approvals"] == [{"in": "a", "reason": "Restart ...?\n", "driver": None}, {"in": "a", "reason": "b", "driver": "two"}]
    assert r'"Restart ...?\n"' in box.cli("check", str(box.workflow)).out


def test_the_reason_is_redacted_bounded_and_marked(box: Sandbox) -> None:
    from unop.contracts import Action, Request
    from unop.defaults.approval import describe

    box.write('import os\n@wf.step("gate")\nasync def gate(ctx):\n    await ctx.request("api", "GET", "/v1/x")\n'
              '    return await ctx.approve("use " + os.environ["UNOP_TEST_TOKEN"])\n')
    run_id, approval = suspended(box)
    assert approval["request"]["args"]["reason"] == "use [REDACTED]" and SECRET.encode() not in box.db.read_bytes()
    shown = describe(Action("d", "r", "s", Request("ctx.approve", "APPROVE", "s", {"reason": "a\x1b[2J\n  secret  none"}), None, 0))
    assert "\x1b" not in shown and r"\u001b[2J\n  secret" in shown and "workflow author" in shown


@pytest.mark.parametrize("reason", ['""', '"x" * 1001', "7"])
def test_a_wrong_reason(box: Sandbox, reason: str) -> None:
    box.write(f'@wf.step("gate")\nasync def gate(ctx):\n    return await ctx.approve({reason})\n')
    done = box.run()
    assert done.code == 1 and "1 to 1000 characters" in done.json["error"] and questions(box) == []


# Undo, budget, hooks, names, abort, and other runs.


def test_no_question_in_an_undo(box: Sandbox) -> None:
    box.allow(post="allow")
    box.write('@wf.undo("back")\nasync def back(ctx, data):\n    await ctx.approve("Undo it?")\n\n@wf.step("a")\nasync def a(ctx):\n'
              '    return (await ctx.request("api", "POST", "/v1/items", undo="back", json={"name": "a"})).body\n')
    assert "back: an undo handler cannot use ctx.approve" in box.cli("check", str(box.workflow)).out
    assert box.run().code == 0
    done = box.cli("rollback", box.run_id(), "--json")
    assert done.json["state"] == "ROLLBACK_FAILED" and "must not wait" in done.json["error"]


def test_budget_and_hooks_ignore_a_question(box: Sandbox) -> None:
    box.allow(post="allow")
    box.write(THEN_POST, extra='# [tool.unop.budget]\n# max_tool_calls = 1\n# [[tool.unop.hooks]]\n# on = "call.before"\n# match = "APPROVE*"\n# command = ["false"]\n')
    run_id, _ = suspended(box)
    box.decide_all()
    assert box.cli("resume", run_id, "--json").code == 0 and box.api.applied == ["a"]


def test_a_connection_cannot_have_the_name(box: Sandbox) -> None:
    box.write('@wf.step("a")\nasync def a(ctx):\n    await ctx.request("ctx.approve", "GET", "/v1/x")\n')
    done = box.run()
    assert done.code == 1 and "cannot have the name" in done.json["error"]


@pytest.mark.parametrize("command", ["rollback", "kill"])
def test_a_closed_run_closes_its_question(box: Sandbox, command: str) -> None:
    box.write(ASK)
    run_id, approval = suspended(box)
    assert box.cli(command, run_id).code == 0
    if command == "kill":
        box.cli("resume", run_id, "--json")
    assert [(row["state"], row["approval"]) for row in questions(box)] == [("CANCELLED", "EXPIRED")]
    assert box.cli("approve", approval["approval_id"]).code == 1


def test_a_lost_branch_closes_its_question(box: Sandbox) -> None:
    box.write('import asyncio\n@wf.step("sort")\nasync def sort(ctx): return 1\n' + ASK + '\n@wf.step("fast")\nasync def fast(ctx):\n    await asyncio.sleep(1)\n    return 2\n')
    (box.work / "routes.toml").write_text('[[routes]]\nfrom = "sort"\nto = ["gate", "fast"]\njoin = "any"\n')
    box.accept()
    done = box.run()
    assert done.code == 0, done.out + done.err
    assert [(row["state"], row["approval"]) for row in questions(box)] == [("CANCELLED", "EXPIRED")]


def test_parallel_questions(box: Sandbox) -> None:
    box.write('import asyncio\n@wf.step("gate")\nasync def gate(ctx):\n    return await asyncio.gather(ctx.approve("a"), ctx.approve("b"))\n')
    run_id, _ = suspended(box)
    box.decide_all()
    assert box.cli("resume", run_id, "--json").code == 75
    box.decide_all("--deny")
    assert box.cli("resume", run_id, "--json").json["output"] == [True, False]


def test_an_answer_is_for_one_run(box: Sandbox) -> None:
    box.write(ASK.replace('"gate")', '"gate", key="k", scope="workflow")'))
    run_id, _ = suspended(box)
    box.decide_all()
    assert box.cli("resume", run_id, "--json").code == 0
    assert box.run().code == 75


def test_a_subflow_asks_with_the_same_rules(box: Sandbox) -> None:
    box.write('@wf.main\nasync def main(ctx):\n    return await ctx.subflow("inner")\n', extra='# [tool.unop.subflows]\n# inner = "inner/workflow.py"\n', accept=False)
    (box.work / "inner").mkdir()
    (box.work / "inner/workflow.py").write_text('# /// script\n# [tool.unop]\n# name = "inner"\n# ///\nfrom unop import Workflow\nwf = Workflow()\n' + ADDED)
    box.accept()
    operator(box, 'approval = "one"')
    answer(box, one="yes", two="yes")
    done = box.run()
    assert done.code == 0 and done.json["output"] is True, done.out + done.err
    assert log(box, "ask") == ["one none", "two none"] and json.loads(questions(box)[0]["request"])["target"] == "inner/gate"


def test_an_isolated_run(box: Sandbox) -> None:
    from test_isolate import PLUGIN as EXECUTOR

    folder = box.home / ".config/unop/plugins/plain"
    folder.mkdir()
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["executor:plain"]\nentrypoint = "plain_executor:Plain"\n')
    (folder / "plain_executor.py").write_text(EXECUTOR)
    operator(box, 'approval = "one"\nexecutor = "plain"')
    answer(box, one="yes", two="no")
    box.write('@wf.step("gate")\nasync def gate(ctx):\n    return [await ctx.approve("a"), await ctx.approve("b", driver="two")]\n')
    done = box.run()
    assert done.code == 0 and done.json["output"] == [True, False], done.out + done.err


# Receipts.


def test_a_receipt_is_in_the_actor_and_in_the_chain(box: Sandbox) -> None:
    operator(box, 'approval = "proof"')
    answer(box, proof="yes", receipt="alice\x1b[2J\n\u202e SHA256:DIGEST")
    box.write(ASK)
    assert box.run().code == 0
    [row] = questions(box)
    assert row["actor"] == f"proof (alice[2J SHA256:{row['action_digest']})"
    [event] = box.rows("SELECT payload FROM events WHERE type = 'approval.GRANTED'")
    assert json.loads(event["payload"])["actor"] == row["actor"]
    assert box.cli("verify-log", box.run_id()).code == 0 and "proof (alice" in box.cli("logs", box.run_id()).out


@pytest.mark.parametrize(("receipt", "actor", "warned"), [("none", "proof", False), ("fail", "proof", True), ("number", "proof", True), ("x" * 900, f"proof ({'x' * 300})", False)])
def test_a_receipt_never_changes_the_decision(box: Sandbox, receipt: str, actor: str, warned: bool) -> None:
    operator(box, 'approval = "proof"')
    answer(box, proof="no", receipt=receipt)
    box.write(ASK)
    done = box.run()
    assert done.code == 0 and done.json["output"] is False and questions(box)[0]["actor"] == actor
    assert any(row["status"] == "WARNING" and "gave no receipt" in row["detail"] for row in done.json["trace"]) is warned


def test_a_receipt_has_no_secret(box: Sandbox) -> None:
    operator(box, 'approval = "proof"')
    answer(box, proof="yes", receipt=f"key {SECRET[:4]}\x07{SECRET[4:]} {SECRET}")
    box.write(ASK.replace("    return", '    await ctx.request("api", "GET", "/v1/x")\n    return'))
    assert box.run().code == 0
    assert questions(box)[0]["actor"] == "proof (key [REDACTED] [REDACTED])" and SECRET.encode() not in Path(box.db).read_bytes()


# The start and the settings of the plugins.


BAD = 'approval = "two"\n[plugins.two]\nwrong = 1\n'


def test_check_shows_a_wrong_setting_of_the_gate_of_the_operator(box: Sandbox) -> None:
    box.write(ADDED)
    keys, table = BAD.split("\n", 1)
    operator(box, keys)
    assert box.cli("check", str(box.workflow)).code == 0
    box.policy.write_text(box.policy.read_text() + table)
    checked = box.cli("check", str(box.workflow), "--json")
    [problem] = checked.json["problems"]
    assert checked.code == 1 and "approval two did not start" in problem and "wrong" in problem


@pytest.mark.parametrize("extra", ["", '# events = ["absent"]\n', '# session = "absent"\n'])
def test_a_plugin_that_does_not_start_leaves_no_run(box: Sandbox, extra: str) -> None:
    if not extra:
        operator(box, 'approval = "absent"')
    box.write(ASK)
    if extra:
        box.workflow.write_text(box.workflow.read_text().replace('# name = "sample"\n', '# name = "sample"\n' + extra))
        box.accept()
    done = box.run()
    assert done.code == 1 and "absent" in done.err
    assert box.rows("SELECT run_id FROM runs") == []


def test_a_resume_with_a_wrong_policy_keeps_the_state(box: Sandbox) -> None:
    box.write(ASK)
    run_id, _ = suspended(box)
    before = box.policy.read_text()
    operator(box, 'approval = "absent"')
    assert box.cli("resume", run_id, "--json").code == 1 and box.state(run_id) == "WAITING_APPROVAL"
    box.policy.write_text(before)
    box.decide_all()
    assert box.cli("resume", run_id, "--json").code == 0


def test_the_plan_shows_nested_settings_without_a_secret() -> None:
    from unop import plan, policy

    table: Any = {"url": "https://u:pw@x.example/hook", "quorum": {"required": 2, "drivers": ["a", {"any": ["b", "c\n"]}]}, "gates": {"people": {"all": ["d"]}},
                  "headers": {"A": "literal", "B": "env://B"}, "long": ["y" * 400]}

    def shown(**names: Any) -> dict[str, Any]:
        layers = [policy.Layer("operator", {**names, "plugins": {"x": table}}), policy.Layer("operator", {})]
        [found] = plan._plugins(type("M", (), {"data": {}})(), layers)
        assert isinstance(found, dict) and isinstance(settings := found["settings"], dict)
        return settings

    gate = shown(approval="x")
    assert gate.pop("long") == '["' + "y" * 298 + "..."
    assert gate == {"url": "https://x.example", "quorum.required": 2, "quorum.drivers": ["a", {"any": ["b", "c "]}], "gates.people.all": ["d"],
                    "headers.A": "...", "headers.B": "env://B"}
    sink = shown(events=["x"])
    assert sink["quorum.drivers"] == ["...", {"any": ["...", "..."]}] and sink["headers.A"] == "..." and sink["quorum.required"] == 2
