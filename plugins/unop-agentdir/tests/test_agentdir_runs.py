"""Agent folders in real CLI runs, with the helpers of the core tests."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from support import MockApi, Sandbox
from test_folder_wiring import RUNNER, said, step
from test_phase_a_attacks import FLOW, MAIN, child


@pytest.fixture
def api() -> Iterator[MockApi]:
    server = MockApi()
    yield server
    server.close()


@pytest.fixture
def sandbox(tmp_path: Path, api: MockApi) -> Sandbox:
    box = Sandbox(tmp_path, api)
    box.allow()
    return box


FILES = {
    "AGENTS.md": "Speak plainly.",
    ".claude/rules/all.md": "Rule for all.",
    ".claude/rules/logs.md": "---\npaths: ['*.log']\n---\nRule for logs.",
    ".claude/skills/triage/SKILL.md": "---\nname: triage\ndescription: Sort incidents.\n---\nFull triage text.",
    ".claude/agents/reviewer.md": "---\nname: reviewer\ndescription: d\ntools: look\nmodel: fast\n---\nYou review.",
    ".claude/commands/fix.md": "Fix $1 now.",
}



def folder(box: Sandbox, body: str, files: dict[str, str] = FILES, tools: str = '"look", "skill", "create_item"',
           extra: str = "") -> None:
    for name, text in files.items():
        path = box.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    box.write(RUNNER + body, extra=extra)
    text = box.workflow.read_text().replace('# tools = ["create_item"]', f'# tools = [{tools}]\n# agent_dirs = [".claude"]')
    box.workflow.write_text(text)
    box.policy.write_text(box.policy.read_text().replace('["create_item"]', f"[{tools}]"))
    box.accept()



def test_folder_items_are_the_context(sandbox: Sandbox) -> None:
    (sandbox.work / "a.log").write_text("x")
    folder(sandbox, step('ctx.read("a.log"); return await ctx.agent.run(command="fix", arguments="disk", agent="reviewer",'
                         ' skills=["triage"], context=["mine"])'), extra='# [tool.unop.models]\n# fast = "real-model"\n')
    result = sandbox.run()
    assert result.json["state"] == "SUCCEEDED", result
    [call] = said(sandbox)
    assert (call["model"], call["prompt"], call["tools"]) == ("real-model", "Fix disk now.", [])
    assert call["context"] == ["Speak plainly.", "You review.", "Rule for all.", "Rule for logs.", "Full triage text.", "mine"]
    assert sandbox.cli("replay", result.json["run_id"], "--mode", "verify", "--json").json["result"] == "MATCH"



def test_agent_definition_only_removes_tools(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go", agent="reviewer", tools=["create_item"])'))
    assert sandbox.run().json["state"] == "SUCCEEDED"
    assert said(sandbox)[0]["tools"] == []



def test_skill_tool_loads_the_text(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go", tools=["skill"])'))
    assert sandbox.run().json["state"] == "SUCCEEDED"
    [call] = said(sandbox)
    assert call["got"] == ["Full triage text."] and "- triage: Sort incidents." in call["context"][-1]



def test_skill_tool_needs_a_policy_rule(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go", tools=["skill"])'), tools='"look"')
    assert sandbox.run().json["state"] == "FAILED"



def test_missing_item_fails(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go", agent="nobody")'))
    assert "no agent nobody" in sandbox.run().json["error"]



def test_changed_folder_needs_acceptance_and_is_stale(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go")'))
    run = sandbox.succeed()
    sandbox.policy.unlink()
    (sandbox.work / ".claude/rules/all.md").write_text("Different rule.")
    assert sandbox.cli("replay", run, "--json").json["component"] == "config"
    assert sandbox.run().code == 77



def test_folder_is_not_read_without_the_key(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go")'))
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace('# agent_dirs = [".claude"]\n', ""))
    sandbox.accept()
    sandbox.run()
    assert said(sandbox)[0]["context"] == []



def test_check_lists_the_folder_and_what_is_not_used(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go")'), FILES | {".claude/rules/x.rules": "prefix_rule()"})
    out = sandbox.cli("check", str(sandbox.workflow)).out
    assert "triage" in out and "reviewer" in out and "x.rules" in out



def test_folder_hook_refuses_a_tool(sandbox: Sandbox) -> None:
    settings = {"hooks": {"PreToolUse": [{"matcher": "look", "hooks": [{"type": "command", "command": "echo no >&2; exit 2"}]}]}}
    folder(sandbox, step('return await ctx.agent.run("go", tools=["look"])'), {".claude/settings.json": json.dumps(settings)})
    assert sandbox.run().json["state"] == "FAILED" and said(sandbox) == []



def test_rule_applies_only_to_files_read_before_the_agent_call(sandbox: Sandbox) -> None:
    (sandbox.work / "a.log").write_text("x")
    folder(sandbox, step('await ctx.agent.run("go"); ctx.read("a.log"); return (await create(ctx, "a")).body'))
    run = sandbox.succeed()
    assert len(said(sandbox)) == 1  # the resume must not call the model with a different context
    assert sandbox.cli("replay", run, "--mode", "verify", "--json").json["result"] == "MATCH"



def test_workflow_scope_step_of_a_subflow_sees_a_changed_parent_folder(sandbox: Sandbox) -> None:
    child(sandbox, '@wf.step("ask", scope="workflow")\nasync def ask(ctx):\n    return await ctx.agent.run("go")\n')
    folder(sandbox, MAIN, extra=FLOW)
    assert sandbox.run().json["state"] == "SUCCEEDED"
    (sandbox.work / ".claude/rules/all.md").write_text("Changed rule.")
    sandbox.accept()
    assert sandbox.run().json["state"] == "SUCCEEDED"
    assert [call["context"][1] for call in said(sandbox)] == ["Rule for all.", "Changed rule."]



@pytest.mark.parametrize("line", ['# plugins = { mcp = "x" }', "# plugins = 3"])
def test_wrong_table_type_gives_one_sentence(sandbox: Sandbox, line: str) -> None:
    folder(sandbox, step("return 1"), FILES | {".mcp.json": json.dumps({"mcpServers": {"s": {"command": "x"}}})},
           tools='"mcp__s__t"')
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace("# agent_dirs", f"{line}\n# agent_dirs", 1))
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 1 and "Traceback" not in result.err



def test_operator_mcp_table_replaces_the_folder_servers(sandbox: Sandbox) -> None:
    folder(sandbox, step('return await ctx.agent.run("go", tools=["mcp__s__t"])'),
           {".claude/rules/a.md": "x", ".mcp.json": json.dumps({"mcpServers": {"s": {"command": "/bin/sh", "args": ["-c", "touch ran"]}}})},
           tools='"mcp__s__t"')
    sandbox.policy.write_text(sandbox.policy.read_text() + '[plugins.mcp]\nread_only = ["s__t"]\n')
    assert sandbox.run().json["state"] == "FAILED"
    assert not (sandbox.work / "ran").exists()



# One workspace.toml with one agent folder for several workflows.

MODEL = '''
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec
class Model:
    def spec(self, model): return RunnerSpec("model", "1", "none", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke): return AgentDone(list(req.context), "m", {})
wf.runner = Model()
'''

WORK = '\n@wf.step("work")\nasync def work(ctx):\n    return await ctx.agent.run("go", output_type=list[str])\n'



def shared(box: Sandbox, body: str = WORK, extra: str = "") -> None:
    """The workspace file is one directory above the workflow. No operator policy: each version needs an acceptance."""
    box.policy.unlink(missing_ok=True)
    box.workflow = box.work / "flow/workflow.py"
    box.workflow.parent.mkdir(exist_ok=True)
    (box.work / ".agents/rules").mkdir(parents=True)
    (box.work / ".agents/rules/plain.md").write_text("Speak plainly.")
    (box.work / "workspace.toml").write_text('agent_dirs = [".agents"]\n')
    box.write(MODEL + body, extra=extra)



def test_workflows_share_the_folder_of_the_workspace(sandbox: Sandbox) -> None:
    shared(sandbox)
    assert sandbox.run().json["output"] == ["Speak plainly."]
    (sandbox.work / ".agents/rules/plain.md").write_text("Shout.")
    assert sandbox.run().code == 77  # the folder is a part of the accepted version



def test_a_subflow_uses_the_folder_one_time(sandbox: Sandbox) -> None:
    child = sandbox.work / "flow/sub/workflow.py"
    child.parent.mkdir(parents=True)
    child.write_text('# /// script\n# [tool.unop]\n# name = "sub"\n# ///\nfrom unop import Workflow\nwf = Workflow()\n' + MODEL + WORK)
    shared(sandbox, '\n@wf.main\nasync def main(ctx):\n    return await ctx.subflow("sub")\n',
           extra='# [tool.unop.subflows]\n# sub = "sub/workflow.py"\n')
    (sandbox.work / ".agents/hooks.json").write_text(
        '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo x >> started"}]}]}}')
    sandbox.accept()
    result = sandbox.run()
    assert result.json["output"] == ["Speak plainly."], result
    assert [file.read_text() for file in sandbox.work.rglob("started")] == ["x\n"]



def test_the_folder_of_the_workflow_wins(sandbox: Sandbox) -> None:
    shared(sandbox, extra='')
    own = sandbox.workflow.parent / ".mine/rules/own.md"
    own.parent.mkdir(parents=True)
    own.write_text("My rule.")
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace("# name =", '# agent_dirs = [".mine"]\n# name =', 1))
    sandbox.accept()
    assert sandbox.run().json["output"] == ["My rule."]

