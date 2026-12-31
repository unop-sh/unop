"""V01_CONTRACT.md sections 4 and 5."""

import subprocess
import sys
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from support import Sandbox
from unop import plugins, schema

EXAMPLE = Path(__file__).parents[2] / "examples" / "01_hello_mock.py"
STEP = '@wf.step("create_one")\nasync def create_one(ctx):\n    await create(ctx, "a")\n'


def test_init_writes_a_commented_config(sandbox: Sandbox) -> None:
    assert sandbox.cli("init", "hello-audit").code == 0
    text = (sandbox.work / "hello-audit" / "config.toml").read_text()
    assert text.startswith("#:schema ")
    assert tomllib.loads(text)["workflow"]["name"] == "hello-audit"
    assert (sandbox.work / "hello-audit" / "workflow.py").exists()


def test_minimal_config_omits_the_option_comments() -> None:
    full, minimal = schema.config_toml("x"), schema.config_toml("x", minimal=True)
    assert tomllib.loads(full) == tomllib.loads(minimal)
    assert len(minimal.splitlines()) < len(full.splitlines())
    assert not [line for line in minimal.splitlines()[1:] if line.startswith("#")]


@pytest.mark.parametrize("topic", ["config", "connections", "policy"])
def test_schema_prints_json_schema(sandbox: Sandbox, topic: str) -> None:
    assert sandbox.cli("schema", topic).json["type"] == "object"


def test_docs_and_skills_print_text(sandbox: Sandbox) -> None:
    assert sandbox.cli("docs", "policy").out.strip()
    assert "unop-from-docs" in sandbox.cli("skills").out
    assert "name: unop-from-docs" in sandbox.cli("skills", "unop-from-docs").out


def test_check_prints_the_plan_and_does_not_execute(sandbox: Sandbox) -> None:
    sandbox.write('open("executed", "w")\n' + STEP, accept=False)
    result = sandbox.cli("check", str(sandbox.workflow))
    assert result.code == 0
    for expected in ("create_one", sandbox.api.url, "POST", "env://UNOP_TEST_TOKEN", "delete_item"):
        assert expected in result.out
    assert not (sandbox.work / "executed").exists()


WEAK = '''import runners
from unop.contracts import RunnerCapabilities
class Weak(runners.SuspendingRunner):
    def spec(self, model):
        return super().spec(model)._replace(capabilities=RunnerCapabilities("best_effort", False, "restart_step"))
wf = Workflow(runner=Weak())
@wf.step("ask_model")
async def ask_model(ctx):
    return await ctx.agent.run("go", output_type=str)
'''


def test_weak_runner_gives_a_warning_and_strict_policy_rejects_it(sandbox: Sandbox) -> None:
    sandbox.write(WEAK)
    result = sandbox.run()
    assert result.code == 0
    assert "structured_outputs" in result.err and "mid_step_resume" in result.err
    sandbox.policy.write_text("require_strict_outputs = true\n" + sandbox.policy.read_text())
    assert sandbox.run().code not in (0, 75)


def test_output_type_is_validated(sandbox: Sandbox) -> None:
    sandbox.write(WEAK.replace("output_type=str", "output_type=int"))
    assert sandbox.run().code not in (0, 75)
    assert sandbox.state(sandbox.run_id()) == "FAILED"


def test_plugin_discovery_does_not_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    info = tmp_path / "unop_fake-0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: unop-fake\nVersion: 0.1\n")
    (info / "entry_points.txt").write_text("[unop.plugins]\nrunner:fake = unop_absent_module:Fake\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    found = plugins.discover()["runner:fake"]
    assert isinstance(found, EntryPoint) and found.value == "unop_absent_module:Fake"


def test_hello_mock_example_runs_without_keys(tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, str(EXAMPLE)], cwd=tmp_path, env={"HOME": str(tmp_path)}, input="",
                          capture_output=True, text=True)
    if "NotImplementedError" in done.stderr:
        raise NotImplementedError(done.stderr.strip().splitlines()[-1])
    assert done.returncode in (0, 75, 77), done.stderr
