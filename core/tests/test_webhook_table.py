"""The table [webhook]: the plan shows it, and it needs an acceptance."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from unop import manifest, plan, policy, schema

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "hello"
# tools = ["note"]
{table}# ///
from unop import Workflow
wf = Workflow()

@wf.step("one")
async def one(ctx) -> str:
    return "ok"
'''


def write(folder: Path, *lines: str) -> Path:
    path = folder / "flow.py"
    path.write_text(FLOW.format(table="".join(f"# {line}\n" for line in ("[tool.unop.webhook]", *lines) if lines)))
    return path


def cli(folder: Path, *args: str) -> subprocess.CompletedProcess[str]:
    home = folder / "home/.config/unop"
    home.mkdir(parents=True, exist_ok=True)
    (home / "policy.toml").write_text('tools = ["note"]\n')
    return subprocess.run([sys.executable, "-m", "unop.cli", *args], cwd=folder, env={"HOME": str(folder / "home"), "PATH": os.environ["PATH"], "HOOK": "never-shown"},
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


def test_the_plan_shows_the_address_and_the_name_of_the_secret(tmp_path: Path) -> None:
    path = write(tmp_path, "enabled = true", 'secret_ref = "env://HOOK"')
    text = cli(tmp_path, "check", str(path)).stdout
    assert "POST /hooks/hello   signed with env://HOOK" in text and "never-shown" not in text
    assert json.loads(cli(tmp_path, "check", str(path), "--json").stdout)["webhook"] == {"route": "/hooks/hello", "secret_ref": "env://HOOK"}
    assert manifest.webhook(manifest.load(write(tmp_path, "enabled = true", 'name = "Other"', 'secret_ref = "env://HOOK"'))) == ("Other", "env://HOOK")
    for lines in (['secret_ref = "env://HOOK"'], ["enabled = false", 'secret_ref = "env://HOOK"'], []):
        assert json.loads(cli(tmp_path, "check", str(write(tmp_path, *lines)), "--json").stdout)["webhook"] is None


def test_config_toml_can_have_the_table_but_a_workspace_cannot(tmp_path: Path) -> None:
    path = write(tmp_path)
    (tmp_path / "config.toml").write_text('[workflow]\nname = "from-config"\n[webhook]\nenabled = true\nsecret_ref = "vault://kv/hook#key"\n')
    assert manifest.webhook(manifest.load(path)) == ("hello", "vault://kv/hook#key")
    (tmp_path / "workspace.toml").write_text('[webhook]\nenabled = true\nsecret_ref = "env://HOOK"\n')
    with pytest.raises(manifest.ManifestError, match="webhook is not permitted here"):
        manifest.load(path)


def test_an_operator_rule_does_not_permit_a_webhook(tmp_path: Path) -> None:
    assert cli(tmp_path, "run", str(write(tmp_path))).returncode == 0  # the policy covers the tools of this file
    done = cli(tmp_path, "run", str(write(tmp_path, "enabled = true", 'secret_ref = "env://HOOK"')))
    assert done.returncode == 77 and "adds rules" not in done.stderr
    assert cli(tmp_path, "run", str(write(tmp_path, "enabled = false", 'secret_ref = "env://HOOK"'))).returncode == 0


@pytest.mark.parametrize("lines", [["enabled = true"], ["enabled = 1", 'secret_ref = "env://A"'], ['secret_ref = "a-real-secret"'],
                                   ['secret_ref = "env://A"', 'name = "a/b"'], ['secret_ref = "env://A"', "path = 1"]])
def test_a_wrong_table_stops_the_command(tmp_path: Path, lines: list[str]) -> None:
    done = cli(tmp_path, "check", str(write(tmp_path, *lines)))
    assert done.returncode == 1 and "webhook" in done.stderr


def test_a_name_that_cannot_be_an_address_is_a_problem(tmp_path: Path) -> None:
    path = write(tmp_path, "enabled = true", 'secret_ref = "env://HOOK"')
    path.write_text(path.read_text().replace('"hello"', '"hello world"'))
    assert any("cannot be in an address" in str(item) for item in plan.build(manifest.load(path), list[policy.Layer]())["problems"])  # type: ignore[union-attr]
    assert "webhook" in schema.json_schema("config")["properties"]  # type: ignore[operator]
