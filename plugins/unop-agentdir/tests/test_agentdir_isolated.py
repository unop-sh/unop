"""An agent folder and 'unop run --isolate': the kernel reads the folder, and the code in the box only names an item."""

import json

from test_isolate import plain, result, write  # noqa: F401
from test_term_and_dry_run import Box, box  # noqa: F401

RUNNER = '''
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec
class Echo:
    def spec(self, model): return RunnerSpec("echo", "1", model or "echo", {}, RunnerCapabilities("none", False, "none"))
    async def start(self, req, invoke): return AgentDone("|".join([req.prompt, *req.context]), "echo", {})
    async def resume(self, *a): raise NotImplementedError
'''


def test_commands_and_rules_work_and_a_program_hook_is_refused(plain: Box) -> None:  # noqa: F811
    directory = plain.home / ".config/unop/plugins/echo"
    directory.mkdir()
    (directory / "plugin.toml").write_text('[plugin]\nprovides = ["runner:echo"]\nentrypoint = "echo_runner:Echo"\n')
    (directory / "echo_runner.py").write_text(RUNNER)
    start = [{"hooks": [{"type": "command", "command": 'touch "$CLAUDE_PROJECT_DIR"/started'}]}]
    for name, text in {"commands/fix.md": "Fix $1 now.", "rules/a.md": "A rule.", "settings.json": json.dumps({"hooks": {"SessionStart": start}})}.items():
        path = plain.work / ".agents" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    write(plain, '@wf.step("a")\nasync def a(ctx):\n    print("in the box")\n    return await ctx.agent.run(command="fix", arguments="disk")', 'runner = "echo"')
    refused = plain.run("run", "flow.py", "--json")
    assert "runs a program outside the isolation" in refused.stderr and not refused.stdout
    (plain.work / ".agents/settings.json").unlink()
    done = plain.run("run", "flow.py", "--json")
    assert result(done).get("output") == "Fix disk now.|A rule.", done
    assert "[plain] in the box" in done.stderr and not (plain.work / "started").exists()
