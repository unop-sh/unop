"""V01_CONTRACT.md sections 3.9, and 3.10 rule 1 in real CLI runs."""

import json
import sys
from typing import Any

import pytest
from support import SECRET, Sandbox

RUNNER = '''
import json, os
from pathlib import Path
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall
SAID = Path(os.environ["HOME"]) / "said"
class Model:
    def spec(self, model): return RunnerSpec("model", "1", model or "none", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        got = [await invoke(ToolCall(t.name, t.name, {"name": "triage"} if t.name == "skill" else {"name": "a"})) for t in req.tools]
        with SAID.open("a") as file:
            file.write(json.dumps({"model": req.spec.model, "prompt": req.prompt, "context": list(req.context),
                                   "tools": [t.name for t in req.tools], "got": got}) + "\\n")
        if "decision" in getattr(req.output_type, "model_fields", {}):
            return AgentDone({"decision": "deny" if "strict" in req.prompt else "allow", "reason": "model"}, "m", {})
        return AgentDone("ok", "m", {})
wf.runner = Model()

@wf.tool(risk="read")
async def look(ctx, name: str) -> str:
    return name

@wf.tool(undo="delete_item")
async def create_item(ctx, name: str) -> str:
    return name
'''
def agent(box: Sandbox, body: str, extra: str = "") -> None:
    """A workflow with a runner and tools."""
    tools = '"look", "create_item"'
    box.write(RUNNER + body, extra=extra, accept=False)
    box.workflow.write_text(box.workflow.read_text().replace('["create_item"]', f"[{tools}]"))
    box.policy.write_text(box.policy.read_text().replace('["create_item"]', f"[{tools}]"))
    box.accept()


def step(code: str) -> str:
    return f'\n@wf.step("work")\nasync def work(ctx):\n    {code}\n'


def said(box: Sandbox) -> list[Any]:
    path = box.home / "said"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_tool_docstring_is_the_description() -> None:
    from unop.execution import arguments_model

    async def look(ctx: Any, name: str) -> str:
        """Look up one name."""
        return name

    assert arguments_model("look", look).model_json_schema()["description"] == "Look up one name."


# Hooks.

CREATE = step('return (await create(ctx, "a")).body')


def hook(on: str, code: str, match: str = "*") -> str:
    command = json.dumps([sys.executable, "-c", code])
    return f'# [[tool.unop.hooks]]\n# on = "{on}"\n# match = "{match}"\n# command = {command}\n'


LOG = "import sys; open('hooks.log','a').write(sys.stdin.read() + chr(10))"


def test_hook_refuses_and_nothing_is_sent(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE, extra=hook("call.before", "print('not today'); raise SystemExit(2)", "POST *"))
    result = sandbox.run().json
    assert result["state"] == "FAILED" and sandbox.api.applied == []
    assert [call["state"] for call in sandbox.calls(result["run_id"])] == ["DENIED"]


def test_broken_guard_refuses(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE, extra=hook("call.before", "raise RuntimeError"))
    assert sandbox.run().json["state"] == "FAILED" and sandbox.api.applied == []


def test_hook_cannot_permit(sandbox: Sandbox) -> None:
    sandbox.write(CREATE, extra=hook("call.before", "import json; print(json.dumps(dict(decision='allow')))"))
    sandbox.allow(post="deny")
    assert sandbox.run().json["state"] == "FAILED" and sandbox.api.applied == []


def test_each_hook_runs_one_time_in_order_without_secrets(sandbox: Sandbox) -> None:
    events = ["run.start", "step.before", "call.before", "call.after", "step.after", "run.end"]
    sandbox.write(CREATE, extra="".join(hook(event, LOG) for event in events))
    run = sandbox.succeed()  # suspends for an approval, then resumes
    text = (sandbox.work / "hooks.log").read_text()
    assert [json.loads(line)["event"] for line in text.splitlines()] == events
    assert SECRET not in text
    assert sandbox.cli("replay", run, "--mode", "verify", "--json").json["result"] == "MATCH"
    assert sandbox.cli("rollback", run, "--json").json["state"] == "ROLLED_BACK"


def test_hook_does_not_block_an_undo(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE, extra=hook("call.before", "raise SystemExit(2)", "DELETE *"))
    run = sandbox.run().json["run_id"]
    assert sandbox.cli("rollback", run, "--json").json["state"] == "ROLLED_BACK"


def test_failed_after_hook_is_a_warning(sandbox: Sandbox) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE, extra=hook("call.after", "raise SystemExit(1)"))
    result = sandbox.run().json
    assert result["state"] == "SUCCEEDED" and "WARNING" in [row["status"] for row in result["trace"]]


@pytest.mark.parametrize("prompt, state", [("Is it safe?", "SUCCEEDED"), ("Be strict.", "FAILED")])
def test_prompt_hook_asks_the_runner(sandbox: Sandbox, prompt: str, state: str) -> None:
    table = f'# [[tool.unop.hooks]]\n# on = "step.before"\n# prompt = "{prompt}"\n'
    agent(sandbox, step("return 1"), extra=table)
    assert sandbox.run().json["state"] == state


# Routes.

ROUTED = '''
def add(name, value):
    @wf.step(name)
    async def one(ctx):
        return value
add("sort", {"severity": "low"})
add("page", "paged")
add("close", "closed")
'''


@pytest.mark.parametrize("equals, to, steps, output", [
    ("low", "close", ["sort", "close"], "closed"), ("high", "close", ["sort", "page", "close"], "closed"),
    ("low", "end", ["sort"], {"severity": "low"})])
def test_route_selects_the_next_step(sandbox: Sandbox, equals: str, to: str, steps: list[str], output: Any) -> None:
    (sandbox.work / "routes.toml").write_text(f'[[routes]]\nfrom = "sort"\nfield = "severity"\nequals = "{equals}"\nto = "{to}"\n')
    sandbox.write(ROUTED)
    result = sandbox.run().json
    assert result["output"] == output
    assert [row["step_id"] for row in sandbox.rows("SELECT step_id FROM step_attempts")] == steps
    assert sandbox.cli("replay", result["run_id"], "--mode", "verify", "--json").json["result"] == "MATCH"


@pytest.mark.parametrize("name, text", [
    ("routes.toml", '[[routes]]\nfrom = "close"\nto = "sort"\n'), ("routes.toml", "x = 1\n"),
    ("hooks.toml", '[[hooks]]\non = "never"\ncommand = "x"\n')])
def test_bad_sidecar_gives_one_sentence(sandbox: Sandbox, name: str, text: str) -> None:
    (sandbox.work / name).write_text(text)
    sandbox.write(ROUTED, accept=False)
    result = sandbox.cli("run", str(sandbox.workflow), "--json")
    assert result.code != 0 and "Traceback" not in result.err
