"""Each template of 'unop init' passes 'unop check' and a dry run, also without the plugin that a real run needs."""

import json
import re

import pytest
from support import Sandbox
from unop import docs, plugins

NAMES = ["minimal", "http-triage", "mail-intake", "parallel-checks", "quorum-approval", "ssh-remediation", "webhook-llm"]
OUTPUT = {"minimal": "hello", "http-triage": "note-7", "mail-intake": "The invoice of March.", "parallel-checks": {"healthy": ["api", "web"], "down": ["worker"]},
          "quorum-approval": "pay-1001 is released", "ssh-remediation": "restarted", "webhook-llm": "lead-7"}
ASKS = {"http-triage": 1, "mail-intake": 1, "quorum-approval": 1, "ssh-remediation": 3, "webhook-llm": 1}


@pytest.fixture(autouse=True)
def no_policy(sandbox: Sandbox) -> None:
    """As for a new user."""
    sandbox.policy.unlink()


def accept(sandbox: Sandbox, file: str) -> None:
    sandbox.workflow = sandbox.work / file
    sandbox.accept()


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("target", ["my-flow", "my_flow.py"])
def test_template(sandbox: Sandbox, name: str, target: str) -> None:
    made = sandbox.cli("init", target, "--template", name)
    assert made.code == 0
    file = target if target.endswith(".py") else f"{target}/workflow.py"
    fixtures = "my_flow.fixtures.json" if target.endswith(".py") else f"{target}/fixtures.json"
    checked = sandbox.cli("check", file, "--json")
    plan = json.loads(checked.out)
    assert checked.code == 0 and plan["workflow"] == "my-flow" and plan["problems"] == [] and plan["webhook"] is None
    accept(sandbox, file)
    has = (sandbox.work / fixtures).exists()
    assert has is (name != "minimal") and (f"--dry-run --fixtures {fixtures}" in made.out) is has
    done = sandbox.cli("run", file, "--dry-run", "--json", *(["--fixtures", fixtures] if has else []))
    result = json.loads(done.out)
    assert (done.code, result["state"], result["output"]) == (0, "SUCCEEDED", OUTPUT[name])
    assert sum(row["status"] == "WOULD_ASK" for row in result["trace"]) == ASKS.get(name, 0)
    assert not [row for row in result["trace"] if row["status"] == "WARNING" and "a real run needs a plugin" not in row["detail"]]
    assert "used the fixture" not in done.err  # no fixture is left over


def test_list(sandbox: Sandbox) -> None:
    shown = sandbox.cli("init", "--list-templates").out.splitlines()
    assert [line.split()[0] for line in shown] == NAMES == list(docs.templates()) and all(len(line.split()) > 5 for line in shown)
    assert [row["name"] for row in json.loads(sandbox.cli("init", "--list-templates", "--json").out)] == NAMES


def test_wrong_use_makes_nothing(sandbox: Sandbox) -> None:
    before = sorted(sandbox.work.iterdir())
    done = sandbox.cli("init", "a.py", "--template", "nope")
    assert done.code == 1 and "no template nope. Available: minimal, http-triage" in done.err
    assert sandbox.cli("init").code == 1 and sorted(sandbox.work.iterdir()) == before
    (sandbox.work / "a.fixtures.json").write_text("mine")
    assert sandbox.cli("init", "a.py", "--template", "http-triage").code == 1 and not (sandbox.work / "a.py").exists()


def test_a_plan_and_a_dry_run_need_no_plugin_but_a_real_run_does(sandbox: Sandbox) -> None:
    sandbox.cli("init", "a.py", "--template", "ssh-remediation")
    text = (sandbox.work / "a.py").read_text().replace('type = "ssh"', 'type = "nosuch"')
    (sandbox.work / "a.py").write_text(text)
    shown = sandbox.cli("check", "a.py")
    accept(sandbox, "a.py")
    assert shown.code == 0 and "connection look: a real run needs a plugin that provides connection:nosuch" in shown.out
    assert sandbox.cli("run", "a.py", "--dry-run", "--fixtures", "a.fixtures.json").code == 0
    real = sandbox.cli("run", "a.py")
    assert real.code == 1 and "no installed plugin provides connection:nosuch" in real.out + real.err


def test_the_plan_refuses_an_operation_that_the_plugin_does_not_have(sandbox: Sandbox) -> None:
    if "connection:ssh" not in plugins.discover():
        pytest.skip("unop-ssh is not installed")
    sandbox.cli("init", "a.py", "--template", "ssh-remediation")
    (sandbox.work / "a.py").write_text((sandbox.work / "a.py").read_text().replace('methods = ["EXEC"]', 'methods = ["RUN"]', 1))
    shown = sandbox.cli("check", "a.py")
    assert shown.code == 1 and "connection look: ssh has no operation RUN. Its operations are EXEC" in shown.out


def test_check_names_a_secret_that_is_too_short(sandbox: Sandbox) -> None:
    sandbox.cli("init", "a.py", "--template", "http-triage")
    name = re.findall(r'secret_ref = "env://(\w+)"', (sandbox.work / "a.py").read_text())[0]
    for value, short in (("lab42", True), ("a-long-secret", False)):
        sandbox.env[name] = value
        shown = sandbox.cli("check", "a.py").out
        assert (f"the secret env://{name} is shorter than 6 characters" in shown) is short and value not in shown, shown
