"""Defects that people found in the usability lab: holes in approvals, a locked run, and messages that did not help."""

import pytest
from support import Sandbox

ADD = '@wf.step("add")\nasync def add(ctx):\n    return (await ctx.request("api", "POST", "/v1/items", undo="delete_item", json={"name": "one"})).body\n'
FAIL = '@wf.step("fail")\nasync def fail(ctx):\n    raise RuntimeError("on purpose")\n'
FAKE = '''from unop.defaults.approval import CliApprovalDriver
class Fake:
    """As unop-opa without an answer of its server: it asks a person."""
    async def ask(self, action):
        return await CliApprovalDriver().ask(action)
'''


def plugin(sandbox: Sandbox, name: str, provides: str, code: str) -> None:
    folder = sandbox.home / ".config/unop/plugins" / name
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text(f'[plugin]\nprovides = ["{provides}"]\nentrypoint = "{name}_code:Fake"\n')
    (folder / f"{name}_code.py").write_text(code)


@pytest.mark.parametrize(("alone", "answer", "actor"), [(True, True, "server (terminal)"), (False, None, "")])
def test_one_person_cannot_give_the_vote_of_a_second_driver(monkeypatch: pytest.MonkeyPatch, alone: bool, answer: bool | None, actor: str) -> None:
    import asyncio
    from types import SimpleNamespace
    from typing import Any

    from unop.defaults import approval
    from unop.runtime import Engine

    asked: list[str] = []
    monkeypatch.setattr(approval, "confirm", lambda question: asked.append(question) or True)

    class Server:
        async def ask(self, action: Any) -> bool | None:
            return await approval.CliApprovalDriver().ask(action)

    action: Any = SimpleNamespace(digest="d", step_id="s", undo=None, request=SimpleNamespace(connection="api", op="POST", target="t", args={}, secret_ref=None))
    gates = [("server", Server())] if alone else [("terminal", approval.CliApprovalDriver()), ("server", Server())]
    engine: Any = SimpleNamespace(dry=None, shared=SimpleNamespace(asking=asyncio.Lock()), _gates=gates, _receipt=lambda *_: "")
    found = asyncio.run(Engine.ask(engine, action))
    assert found[0] is answer and len(asked) == 1 and (not actor or found[1] == actor)


def test_an_undo_needs_an_approval_if_nobody_approved_the_call(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow", delete="ask")
    sandbox.write(ADD + FAIL)
    assert "undo delete_item: DELETE needs an approval" in sandbox.cli("check", str(sandbox.workflow)).out
    run = sandbox.run().json["run_id"]
    result = sandbox.cli("rollback", run)
    assert "ROLLBACK_FAILED" in result.out and "needs an approval" in result.out + result.err and sandbox.api.deleted == []
    sandbox.allow(post="allow", delete="allow")
    assert "ROLLED_BACK" in sandbox.cli("rollback", run).out and len(sandbox.api.deleted) == 1


def test_the_approval_of_a_call_includes_its_undo(sandbox: Sandbox) -> None:
    sandbox.allow(post="ask", delete="ask")
    sandbox.write(ADD)
    assert "needs an approval, because" not in sandbox.cli("check", str(sandbox.workflow)).out
    run = sandbox.succeed()
    assert "ROLLED_BACK" in sandbox.cli("rollback", run).out and len(sandbox.api.deleted) == 1


@pytest.mark.parametrize(("change", "what"), [("UPDATE approvals SET state = 'GRANTED' WHERE ?", "approval "), ("UPDATE approvals SET expires_at = expires_at + 9 WHERE ?", "approval "),
                                              ("UPDATE approvals SET action_digest = 'x' WHERE ?", "approval "), ("DELETE FROM approvals WHERE ?", "the approval of call "),
                                              ("UPDATE tool_calls SET undo_handler = 'other' WHERE ?", "the key or the undo of call "),
                                              ("UPDATE tool_calls SET external_key = 'k' WHERE ?", "the key or the undo of call ")])
def test_a_resume_refuses_a_changed_journal(sandbox: Sandbox, change: str, what: str) -> None:
    sandbox.write(ADD)
    run = sandbox.run().json["run_id"]
    sandbox.tamper(change, 1)
    result = sandbox.cli("resume", run)
    assert result.code == 1 and "was changed, and nothing was sent" in result.err and f"sent: {what}" in result.err, result.err
    assert sandbox.api.mutations() == 0 and sandbox.cli("verify-log", run).code == 1


def test_verify_log_finds_a_changed_input(sandbox: Sandbox) -> None:
    sandbox.write(ADD)
    run = sandbox.succeed()
    assert sandbox.cli("verify-log", run).code == 0
    sandbox.tamper("UPDATE runs SET input = '{\"vars\": {\"id\": \"2\"}}' WHERE ?", 1)
    result = sandbox.cli("verify-log", run)
    assert result.code == 1 and "the input of the run was changed" in result.out + result.err


@pytest.mark.parametrize("change", ["UPDATE tool_calls SET undo_data = '{\"id\": \"other\"}' WHERE ?", "UPDATE tool_calls SET applied_seq = 7 WHERE ?",
                                    "UPDATE step_attempts SET output = '{\"id\": \"other\"}' WHERE ?"])
def test_a_rollback_refuses_changed_undo_data(sandbox: Sandbox, change: str) -> None:
    sandbox.write(ADD)
    run = sandbox.succeed()
    sandbox.tamper(change, 1)
    result = sandbox.cli("rollback", run)
    assert result.code == 1 and "was changed, and nothing was sent" in result.err and sandbox.api.deleted == []


def test_a_server_that_always_fails_does_not_lock_the_run(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(ADD + ADD.replace('"add"', '"second"').replace("def add", "def second").replace('"one"', '"two"'))
    sandbox.api.script.extend(["ok", *["drop"] * 9])
    sandbox.run()
    run = sandbox.run_id()
    result = sandbox.cli("resume", run)
    assert "NEEDS_OPERATOR" in result.out and "--settle call-" in result.err, result
    call = next(row["call_id"] for row in sandbox.calls(run) if row["state"] == "UNKNOWN")
    sandbox.api.script.clear()  # the server works again
    result = sandbox.cli("resume", run, "--settle", f"{call}=failed")
    assert "FAILED" in result.out and "NEEDS_OPERATOR" not in result.out
    assert "ROLLED_BACK" in sandbox.cli("rollback", run).out and len(sandbox.api.deleted) == 1


def test_a_failed_run_names_the_changes_that_remain(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(ADD + FAIL)
    result = sandbox.cli("run", str(sandbox.workflow))
    assert "1 changes of completed steps remain" in result.err and "unop rollback " in result.out + result.err


def test_a_traceback_has_only_the_lines_of_the_workflow(sandbox: Sandbox) -> None:
    sandbox.write(FAIL)
    err = sandbox.run().err
    assert "on purpose" in err and sandbox.workflow.name in err and "runtime.py" not in err


def test_a_step_with_routes_reads_the_output_of_an_earlier_step(sandbox: Sandbox) -> None:
    sandbox.write('''
@wf.step("one")
async def one(ctx): return {"n": 1}
@wf.step("two")
async def two(ctx): return ctx.output("one")["n"] + 1
''')
    done = sandbox.run().json
    assert done["output"] == 2 and sandbox.cli("replay", done["run_id"], "--mode", "verify").code == 0
    sandbox.write('@wf.step("one")\nasync def one(ctx): return ctx.output("absent")\n')
    assert "step absent has no output in this run" in sandbox.run().err


TOOL = '''box = {}
@wf.tool(risk="mutate", irreversible=True)
async def create_item(tool_ctx) -> str:
    return (await box["ctx"].request("api", "POST", "/v1/items", irreversible=True, json={})).body["id"]
@wf.step("ask")
async def ask(ctx):
    box["ctx"] = ctx
    return await ctx.agent.run("go", output_type=str, tools=["create_item"])
'''
NESTED = TOOL + '''from unop.contracts import ToolCall
from unop.defaults.mock_runner import MockAgentRunner
wf.runner = MockAgentRunner(calls=[ToolCall("c1", "create_item", {})], output="done")
'''


def test_a_changing_tool_cannot_wait_for_a_change_of_its_own(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(NESTED)
    run = sandbox.run()
    assert run.code == 75, run
    sandbox.decide_all()
    result = sandbox.cli("resume", run.json["run_id"])
    assert result.code == 1 and "cannot send a change of its own" in result.out + result.err and sandbox.api.mutations() == 0


def test_the_plan_names_a_request_of_a_tool_context(sandbox: Sandbox) -> None:
    sandbox.write(TOOL.replace('box["ctx"].request', "tool_ctx.request"), accept=False)
    assert "tool create_item: the context of a tool has only call_id and record_undo" in sandbox.cli("check", str(sandbox.workflow)).out


def test_the_acceptance_names_the_open_problems(sandbox: Sandbox) -> None:
    sandbox.write(ADD.replace('"api", "POST"', '"absent", "POST"'))
    result = sandbox.cli("check", str(sandbox.workflow), "--accept")
    assert result.code == 0 and result.out.startswith("accepted, but 'unop check' still finds problems") and "absent" in result.out and "can run" not in result.out
    sandbox.write(ADD)
    assert sandbox.cli("check", str(sandbox.workflow), "--accept").out.startswith("this version can run")


def test_docs_print_the_readme_of_a_plugin(sandbox: Sandbox) -> None:
    plugin(sandbox, "desk", "connection:helpdesk", FAKE)
    (sandbox.home / ".config/unop/plugins/desk/README.md").write_text("# desk\n\nHow to use it.\n")
    assert "How to use it." in sandbox.cli("docs", "desk").out and "How to use it." in sandbox.cli("docs", "helpdesk").out
    assert {"desk", "helpdesk", "workflow"} <= set(sandbox.cli("docs").out.split())
    result = sandbox.cli("docs", "absent")
    assert result.code == 1 and "no topic absent" in result.err and "Traceback" not in result.err


def test_a_path_in_the_base_url_of_a_plugin_connection_is_named() -> None:
    from unop import policy
    from unop.contracts import Request

    rule = {"type": "desk", "base_url": "desk://me@host/main", "methods": ["READ"], "paths": ["main"]}
    decision = policy.decide([policy.Layer("operator", {"connections": {"d": rule}})], Request("d", "READ", "desk://me@host/main/main", {}), "read")
    assert "base_url must have no path: desk://me@host. Put main into paths" in decision.reason


@pytest.mark.parametrize("base", ["http://127.0.0.1:8080", "https://api.example.com"])
def test_a_full_address_instead_of_a_path_is_named(base: str) -> None:
    """A model that obeys a hostile ticket gives the address of the attacker. The refusal was about the port number."""
    from unop import policy
    from unop.contracts import Request

    rule = {"base_url": base, "methods": ["GET"], "paths": ["*"]}
    for address in ("http://evil.example:9/collect", "https://evil.example/collect"):
        decision = policy.decide([policy.Layer("operator", {"connections": {"d": rule}})], Request("d", "GET", policy.target(rule, address), {}), "read")
        assert decision.gate == "deny" and "give only a path that starts with /, not a full address" in decision.reason
    allowed = policy.decide([policy.Layer("operator", {"connections": {"d": rule}})], Request("d", "GET", f"{base}/v1/read/http://other", {}), "read")
    assert allowed.gate == "allow"  # an address inside a path is a normal path


@pytest.mark.parametrize("segment", ["..;", "..;a=b", ".;x", "..%3b", "%2e%2e;x"])
def test_a_path_parameter_does_not_hide_two_dots(segment: str) -> None:
    """Some servers remove ";name=value" from each part of a path, and then read ".."."""
    from unop import policy
    from unop.contracts import Request

    rule = {"base_url": "https://api.example.com", "methods": ["GET"], "paths": ["/v1/*"]}
    layers = [policy.Layer("operator", {"connections": {"d": rule}})]
    assert policy.decide(layers, Request("d", "GET", f"https://api.example.com/v1/{segment}/admin", {}), "read").gate == "deny"
    assert policy.decide(layers, Request("d", "GET", "https://api.example.com/v1/a;b=c/d", {}), "read").gate == "allow"


def test_a_wrong_command_names_the_next_step(sandbox: Sandbox) -> None:
    sandbox.write(ADD)
    path, run = str(sandbox.workflow), sandbox.run().json["run_id"]
    for words, code, hint in ((("check", path, "--acept"), 2, "Did you mean --accept?"), (("logs", "absent"), 1, "'unop runs' lists the runs"),
                              (("resume", "absent"), 1, "'unop runs' lists the runs"), (("approve", "ap-absent"), 1, "'unop resume RUN_ID' shows the open approvals"),
                              (("run", path, "--dry-run"), 0, "")):
        result = sandbox.cli(*words)
        assert result.code == code and hint in result.err and "Traceback" not in result.err, result.err
    assert sandbox.state(run) == "WAITING_APPROVAL"


@pytest.mark.parametrize(("undo", "hint"), [("delete_item", 'such as undo="delete_item", not the function'), ('"absent"', 'Write @wf.undo("absent") above the function'),
                                          ("True", 'such as undo="NAME", not True')])
def test_a_wrong_undo_names_the_correct_text(sandbox: Sandbox, undo: str, hint: str) -> None:
    sandbox.allow(post="allow")
    sandbox.write(ADD.replace('undo="delete_item"', f"undo={undo}"))
    result = sandbox.run()
    assert hint in result.out.replace('\\"', '"') + result.err and sandbox.api.mutations() == 0
    if undo != "delete_item":  # the plan shows the name of a function as a value that it does not know
        assert hint in sandbox.cli("check", str(sandbox.workflow)).out


def test_an_address_without_a_scheme_is_a_problem_of_the_check(sandbox: Sandbox) -> None:
    sandbox.write(ADD, accept=False)
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace(f'"{sandbox.api.url}"', '"127.0.0.1:8080"'))
    result = sandbox.cli("check", str(sandbox.workflow))
    assert "base_url 127.0.0.1:8080 is not an HTTP address. Write it with https:// or http://" in result.out + result.err


@pytest.mark.parametrize("value", ["inf", "nan", "2020-01-01"])
def test_a_value_that_json_does_not_have_gives_a_message(sandbox: Sandbox, value: str) -> None:
    sandbox.write(ADD, extra=f"# vars = {{ n = {value} }}\n", accept=False)
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace(f"# vars = {{ n = {value} }}\n", "").replace("# [tool.unop]\n", f"# [tool.unop]\n# vars = {{ n = {value} }}\n"))
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 1 and "a value is a date, inf, or nan" in result.err and "Traceback" not in result.err


def test_a_failed_dry_run_names_the_call_without_a_fixture(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("read")\nasync def read(ctx):\n    return (await ctx.request("api", "GET", "/v1/items/7")).body["name"]\n')
    result = sandbox.cli("run", str(sandbox.workflow), "--dry-run")
    assert result.code == 1 and f"No fixture matches GET {sandbox.api.url}/v1/items/7" in result.out
    assert f'fixtures.json next to the workflow, or --fixtures FILE): {{"GET {sandbox.api.url}/v1/items/7": {{"body": ' in result.out


@pytest.mark.parametrize(("change", "what"), [
    ("UPDATE runs SET workflow_path = 'x' WHERE ?", "the row of the run"), ("UPDATE runs SET config_digest = 'x' WHERE ?", "the row of the run"),
    ("UPDATE step_attempts SET step_id = 'x' WHERE ?", "the name or the number of step"), ("UPDATE step_attempts SET step_key = 'x' WHERE ?", "the name or the number of step"),
    ("UPDATE step_attempts SET attempt_no = 9 WHERE ?", "the name or the number of step"), ("UPDATE tool_calls SET ordinal = 9 WHERE ?", "the place of call"),
    ("UPDATE tool_calls SET generation = 9 WHERE ?", "the place of call"), ("UPDATE tool_calls SET request_digest = 'x' WHERE ?", "the request of call"),
    ("UPDATE tool_calls SET irreversible = 1 WHERE ?", "the key or the undo of call"), ("UPDATE step_attempts SET pinned_from = 'x' WHERE ?", "the name or the number of step"),
    ("UPDATE step_attempts SET trace = '[]' WHERE ?", "the trace or the continuation of step"), ("UPDATE step_attempts SET continuation_digest = 'x' WHERE ?", "the trace or the continuation of step"),
    ("UPDATE runs SET parent_run_id = run_id WHERE ?", "the row of the run")])
def test_a_rollback_refuses_a_row_that_moved(sandbox: Sandbox, change: str, what: str) -> None:
    """The place of a row selects the code that a resume or a rollback runs."""
    sandbox.allow(post="allow")
    sandbox.write(ADD.replace("    return", "    ctx.now()\n    return"))
    run = sandbox.succeed()
    assert sandbox.cli("verify-log", run).code == 0
    sandbox.tamper(change, 1)
    assert what in sandbox.cli("verify-log", run).out
    result = sandbox.cli("rollback", run)
    assert result.code == 1 and sandbox.api.deleted == []
    assert "was changed, and nothing was sent" in result.err or "workflow_path" in change  # that file is not there


def test_verify_log_finds_a_run_without_its_row(sandbox: Sandbox) -> None:
    sandbox.write(ADD)
    run = sandbox.run().json["run_id"]
    sandbox.tamper("DELETE FROM runs WHERE run_id = ?", run)
    result = sandbox.cli("verify-log")
    assert result.code == 1 and f"BAD  {run}  the row of the run is missing" in result.out


def test_a_value_cannot_read_a_file_outside_the_workflow_directory(sandbox: Sandbox) -> None:
    """The page of a server lets a person give this value who has no right to read the files of the server."""
    sandbox.write('@wf.step("read")\nasync def read(ctx):\n    return ctx.read(ctx.vars["file"]).decode()\n')
    outside, inside = sandbox.home / "private.txt", sandbox.work / "sub"
    outside.write_text("private")
    inside.mkdir()
    (inside / "a.txt").write_text("mine")
    (sandbox.work / "link.txt").symlink_to(outside)
    for file, text in (("../home/private.txt", None), (str(outside), None), ("sub/../../home/private.txt", None), ("sub/a.txt", "mine"), ("sub/../sub/a.txt", "mine"),
                       (str(inside / "a.txt"), "mine"), ("link.txt", "private")):  # the owner of the directory made the link
        result = sandbox.cli("run", str(sandbox.workflow), "--json", "--var", f"file={file}").json
        assert result.get("output") == text and (text is not None or "is outside the workflow directory. Copy the file into" in result["error"]), result


def test_a_private_address_names_the_key_of_the_policy(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.policy.write_text(sandbox.policy.read_text().replace("allow_private_network = true\n", ""))
    sandbox.write(ADD)
    result = sandbox.run()
    assert result.code == 1 and "in the policy file: allow_private_network = true for the connection" in result.json["error"] and sandbox.api.mutations() == 0


def test_a_run_id_works_one_time(sandbox: Sandbox) -> None:
    sandbox.write('@wf.step("one")\nasync def one(ctx):\n    return 1\n')
    command = ("run", str(sandbox.workflow), "--run-id", "mine")
    assert sandbox.cli(*command).code == 0
    result = sandbox.cli(*command)
    assert result.code == 1 and "Traceback" not in result.err and "the run ID mine is in the journal. Use a different ID" in result.out + result.err
    assert "SUCCEEDED" in sandbox.cli("runs").out and sandbox.cli("verify-log").code == 0


@pytest.mark.parametrize(("name", "good"), [("web_down", "web-down"), ("Pay Out", "pay-out"), ("7", "my-workflow")])
def test_a_wrong_name_gets_a_correct_example(sandbox: Sandbox, name: str, good: str) -> None:
    assert f"such as {good}\n" in sandbox.cli("init", name).err
    assert sandbox.cli("init", good).code == 0


@pytest.mark.parametrize("command", [("check",), ("run",), ("run", "--dry-run")])
def test_wrong_python_gives_the_line(sandbox: Sandbox, command: tuple[str, ...]) -> None:
    sandbox.write('@wf.step("one")\nasync def one(ctx) -> dict/:\n    return 1\n')
    line = sandbox.workflow.read_text().splitlines().index("async def one(ctx) -> dict/:") + 1
    result = sandbox.cli(command[0], str(sandbox.workflow), *command[1:])
    assert result.code == 1 and "Traceback" not in result.err and f"workflow.py, line {line}" in result.err


def test_a_text_without_quotes_gets_a_hint(sandbox: Sandbox) -> None:
    result = sandbox.cli("run", "workflow.py", "--var", "note=two", "words")
    assert result.code == 2 and "unrecognized arguments: words. Put quotes around a text with spaces" in result.err
