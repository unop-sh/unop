"""Friction from the dogfooding report: unset secrets, exit code 77, and config access."""

import shlex
from pathlib import Path

from support import SECRET, Sandbox

STEP = '@wf.step("one")\nasync def one(ctx):\n    return (await ctx.request("api", "GET", "/v1/items/1")).body["path"]\n'


def test_check_names_an_unset_secret_and_never_a_value(sandbox: Sandbox) -> None:
    sandbox.write(STEP)
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 0 and "Warnings" not in result.out and SECRET not in result.out + result.err
    del sandbox.env["UNOP_TEST_TOKEN"]
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 0 and "environment variable UNOP_TEST_TOKEN is not set" in result.out
    assert sandbox.cli("check", str(sandbox.workflow), "--json").json["warnings"]


def test_check_shows_the_capabilities_of_the_declared_runner(sandbox: Sandbox) -> None:
    plugin = sandbox.home / ".config/unop/plugins/weak"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["runner:weak"]\nentrypoint = "weak_runner:Weak"\n')
    (plugin / "weak_runner.py").write_text(
        "from unop.contracts import RunnerCapabilities, RunnerSpec\nclass Weak:\n    def spec(self, model):\n"
        '        return RunnerSpec("weak", "1", "m", {}, RunnerCapabilities("best_effort", False, "restart_step"))\n')
    (sandbox.work / "config.toml").write_text('runner = "weak"\n[workflow]\nname = "sample"\n')
    sandbox.write(STEP, accept=False)
    result = sandbox.cli("check", str(sandbox.workflow))
    assert "structured_outputs = best_effort" in result.out and "mid_step_resume = restart_step" in result.out, result.err


def test_exit_77_prints_a_command_that_accepts(sandbox: Sandbox) -> None:
    sandbox.policy.unlink()
    sandbox.write(STEP, accept=False)
    result = sandbox.run()
    assert result.code == 77 and "Traceback" not in result.err
    line = next(line.strip() for line in result.err.splitlines() if line.startswith("  cd "))
    words = shlex.split(line)
    assert words == ["cd", str(sandbox.work.resolve()), "&&", "unop", "run", str(sandbox.workflow)]
    assert "connections.api, tools.create_item" in result.err and str(sandbox.policy) in result.err


def test_ctx_config_has_the_custom_and_plugin_tables(sandbox: Sandbox) -> None:
    (sandbox.work / "config.toml").write_text(
        '[workflow]\nname = "sample"\n[custom.team]\nname = "ops"\n[plugins.demo]\nlimits = [1, 2]\n')
    sandbox.write('''
@wf.step("one")
async def one(ctx):
    ctx.config["plugins"]["demo"]["limits"].append(3)  # a copy
    return ctx.config["custom"]["team"]["name"]
@wf.main
async def main(ctx):
    return [await one(ctx), ctx.config["plugins"]["demo"]["limits"][:2]]
''')
    assert sandbox.run().json["output"] == ["ops", [1, 2]]
    assert Path(sandbox.work / "config.toml").read_text().count("limits = [1, 2]") == 1
