"""cli_name in the operator policy: only that program name starts the command line. The children of unop continue to work."""

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from support import Sandbox

from unop import cli, hooks, policy

MODULE = [sys.executable, "-m", "unop.cli"]
UNOP = Path(sys.executable).parent / ("unop.exe" if os.name == "nt" else "unop")
FLOW = '@wf.step("work")\nasync def work(ctx):\n    return (await create(ctx, "a")).body\n'
TRIGGER = '''
import os
from pathlib import Path

class Once:
    def __init__(self, **settings): pass
    async def listen(self, dispatch):
        (Path(os.environ["HOME"]) / "state").write_text((await dispatch({"number": 1}))["state"])
'''


@pytest.fixture
def ops(sandbox: Sandbox) -> Path:
    """The alias ops, and a policy that permits only this name."""
    folder = sandbox.home / "bin"
    folder.mkdir()
    done = sandbox._run([str(UNOP), "alias", "ops", "--dir", str(folder)], check=True)
    line = done.out.splitlines()[-1]
    assert line == 'cli_name = "ops"' and str(sandbox.policy) in done.out
    assert "is not in PATH" in done.err and "cli_name" not in sandbox.policy.read_text()
    sandbox.policy.write_text(f"{line}\n{sandbox.policy.read_text()}")
    return folder / ("ops.exe" if os.name == "nt" else "ops")


def test_without_the_key_each_name_works(sandbox: Sandbox) -> None:
    sandbox.write(FLOW)
    for command in ([str(UNOP)], MODULE):
        done = sandbox._run([*command, "run", str(sandbox.workflow)])
        assert done.code == 75
        assert "Next: unop approve " in done.out and " && unop resume " in done.out
    assert sandbox._run([*MODULE, "docs", "--help"]).out.startswith("usage: unop docs ")


@pytest.mark.parametrize("words", [["docs", "run"], ["runs"], ["--help"], [], ["daemon"], ["alias", "x"]])
def test_other_names_are_not_found(ops: Path, sandbox: Sandbox, words: list[str]) -> None:
    for command, typed in (([str(UNOP)], "unop"), (MODULE, "unop.cli")):
        assert sandbox._run([*command, *words]) == (127, "", f"{typed}: command not found\n")


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file names")
def test_the_refused_name_cannot_control_the_terminal(ops: Path, sandbox: Sandbox) -> None:
    link = ops.with_name("a\x1b[2Jb\n")
    link.symlink_to(UNOP)
    assert sandbox._run([str(link)]) == (127, "", "a[2Jb: command not found\n")


def test_the_alias_works_and_is_in_each_hint(ops: Path, sandbox: Sandbox) -> None:
    sandbox.write(FLOW, accept=False)
    sandbox.policy.write_text('cli_name = "ops"\n')
    refused = sandbox._run([str(ops), "run", str(sandbox.workflow)])
    assert refused.code == 77 and "&& ops run " in refused.err
    sandbox.allow()
    sandbox.policy.write_text('cli_name = "ops"\n' + sandbox.policy.read_text())
    run = sandbox._run([str(ops), "run", str(sandbox.workflow)])
    assert run.code == 75, run.err
    run_id = sandbox.run_id()
    hint = run.out.split("Next: ")[1].strip()
    assert hint.startswith("ops approve ") and hint.endswith(f" && ops resume {run_id}") and "unop " not in hint
    for command in hint.split(" && "):
        assert sandbox._run([str(ops), *command.split()[1:]]).code == 0
    assert sandbox._run([str(ops), "init", "new.py"]).out.endswith("next: ops check new.py\n")
    assert sandbox._run([str(ops), "docs", "--help"]).out.startswith("usage: ops docs ")
    sandbox._run([str(ops), "kill", "--all"], check=True)
    halted = sandbox._run([str(ops), "run", str(sandbox.workflow)])
    assert halted.code == 1 and "'ops rearm' opens it" in halted.err


def test_a_workflow_hook_and_listen_work(ops: Path, sandbox: Sandbox) -> None:
    plugin = sandbox.home / ".config/unop/plugins/once"
    plugin.mkdir(parents=True)
    (plugin / "once_trigger.py").write_text(TRIGGER)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["trigger:once"]\nentrypoint = "once_trigger:Once"\n')
    header = '# /// script\n# requires-python = ">=3.12"\n# dependencies = ["unop"]\n# [tool.unop]\n# name = "guard"\n# ///\n'
    guard = sandbox.work / "guard.py"
    guard.write_text(header + "from pathlib import Path\nfrom unop import Workflow\nwf = Workflow()\n"
                     f"@wf.step('look')\nasync def look(ctx):\n    Path({str(sandbox.home / 'guard')!r}).write_text('ran')\n    return {{'decision': 'allow'}}\n")
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    return 1\n',
                  extra='# [[tool.unop.hooks]]\n# on = "step.before"\n# workflow = "guard.py"\n', accept=False)
    text = sandbox.workflow.read_text().replace('# name = "sample"', '# name = "sample"\n# trigger = "once"')
    sandbox.workflow.write_text(text)
    main = sandbox.workflow
    for path in (guard, main):
        sandbox.workflow = path
        sandbox.accept()
    done = sandbox._run([str(ops), "listen", str(main)])
    assert done.code == 0, done.err
    assert (sandbox.home / "state").read_text() == "SUCCEEDED"
    assert (sandbox.home / "guard").read_text() == "ran"


@pytest.mark.parametrize("module", ["unop.hooks", "unop_daemon.workspace", "unop_tui.cli", "unop_a2a.server"])
def test_the_child_command_of_each_program_works(ops: Path, sandbox: Sandbox, module: str) -> None:
    child = pytest.importorskip(module, exc_type=ImportError).CLI
    assert child[-1] == hooks.CLI[-1]
    assert sandbox._run([*child, "docs", "workflow"], check=True).out


def test_the_daemon_and_the_worker_start_children(ops: Path, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("unop_daemon")
    worker = pytest.importorskip("unop_postgres.worker")
    assert worker.Worker.__init__.__defaults__ == (hooks.CLI,)
    sandbox.write(FLOW)
    monkeypatch.setenv("HOME", str(sandbox.home))
    space = importlib.import_module("unop_daemon.workspace").Workspace(sandbox.work)
    child = space.command("check", str(sandbox.workflow), "--json")
    assert child.code == 0 and json.loads(child.out)["problems"] == []


@pytest.mark.parametrize("value", ['""', '"-x"', '"a/b"', '"../ops"', '"a b"', '"a.b"', '"ops\\n"', '"ö"', "7", '["ops"]', "false"])
def test_a_wrong_value_is_a_policy_error(ops: Path, sandbox: Sandbox, value: str) -> None:
    text = sandbox.policy.read_text().replace('"ops"', value, 1)
    sandbox.policy.write_text(text)
    for command in ([str(ops)], [str(UNOP)], MODULE):
        done = sandbox._run([*command, "runs"])
        assert done.code == 1 and "operator policy: cli_name" in done.err and str(sandbox.policy) in done.err


def test_a_wrong_policy_file_keeps_its_error(ops: Path, sandbox: Sandbox) -> None:
    sandbox.write(FLOW)
    good = sandbox.policy.read_text()
    for text, message in (("unknown = 1\n" + good, "operator policy: 'unknown' is not a key"), ("= broken\n" + good, "policy.toml: ")):
        sandbox.policy.write_text(text)
        for command in ([str(ops)], [str(UNOP)]):
            done = sandbox._run([*command, "run", str(sandbox.workflow)])
            assert done.code == 1 and message in done.err and "Traceback" not in done.err


def test_two_files_must_agree() -> None:
    def layers(*names: str) -> list[policy.Layer]:
        return [policy.Layer("operator", {"cli_name": name}) for name in names]

    assert policy.cli_name([policy.Layer("operator", {}), *layers("ops")]) == "ops"
    assert policy.cli_name(layers("ops", "ops")) == "ops"
    with pytest.raises(policy.PolicyError, match="different values for cli_name"):
        policy.cli_name(layers("ops", "other"))


def test_an_author_cannot_set_the_key(sandbox: Sandbox) -> None:
    sandbox.write(FLOW, extra='# cli_name = "ops"\n', accept=False)
    assert sandbox.cli("check", str(sandbox.workflow)).code == 1
    sandbox.write(FLOW, accept=False)
    (sandbox.work / "workspace.toml").write_text('cli_name = "ops"\n')
    done = sandbox.cli("check", str(sandbox.workflow))
    assert done.code == 1 and "cli_name" in done.err


def test_alias_repeats_and_replaces_nothing(sandbox: Sandbox) -> None:
    folder = sandbox.home / "bin"
    assert sandbox.cli("alias", "ops", "--dir", str(folder)).code == 1 and not folder.exists()
    folder.mkdir()
    sandbox.env["PATH"] = os.pathsep.join([str(folder), sandbox.env["PATH"]])
    for _ in range(2):
        done = sandbox.cli("alias", "ops", "--dir", str(folder))
        assert done.code == 0 and done.err == ""
    (folder / UNOP.name.replace("unop", "mine")).write_text("my file")
    refused = sandbox.cli("alias", "mine", "--dir", str(folder))
    assert refused.code == 1 and "exists and is not a link" in refused.err
    assert (folder / UNOP.name.replace("unop", "mine")).read_text() == "my file"
    for name in ("", "../x", "a b", "a.b", "x" * 65):
        assert sandbox.cli("alias", name, "--dir", str(folder)).code == 1
    assert len(list(folder.iterdir())) == 2


def test_a_call_from_python_has_no_typed_name(ops: Path, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HOME", str(sandbox.home))
    monkeypatch.setattr(sys, "argv", ["pytest", "docs", "workflow"])
    assert cli.main(["docs", "workflow"]) == 0
    capsys.readouterr()
    assert cli.main() == 127
    assert capsys.readouterr() == ("", "pytest: command not found\n")


def test_plugin_add_does_not_show_a_credential(sandbox: Sandbox) -> None:
    for more in ([], ["--yes"]):
        done = subprocess.run([*MODULE, "plugin", "add", "https://me:tok-s3cret@git.example/a/b", *more], env=sandbox.env, cwd=sandbox.work,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        assert done.returncode == 1 and "has a credential" in done.stderr and "s3cret" not in done.stdout + done.stderr
