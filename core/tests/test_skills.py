"""The built-in skills agree with the program."""

import json
import re
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

from support import Sandbox
from unop.cli import SKILLS, build_parser

NAMES = {"unop-connect", "unop-find-or-build", "unop-from-docs", "unop-plugin-author", "unop-workspace-docs"}


def test_each_skill_is_listed_and_named_as_its_directory(sandbox: Sandbox) -> None:
    listed = sandbox.cli("skills").out
    for name in NAMES:
        text = sandbox.cli("skills", name).out
        assert name in listed and re.match(rf"---\nname: {name}\ndescription: \S", text)
    assert {path.name for path in SKILLS.iterdir()} == NAMES


def test_install_copies_all_skills_to_the_selected_place(sandbox: Sandbox) -> None:
    home = Path(sandbox.env["HOME"])
    places = [((), sandbox.work / ".agents/skills"), (("--global",), home / ".agents/skills"), (("--dir", "my tool/skills"), sandbox.work / "my tool/skills")]
    for options, base in places:
        done = sandbox.cli("skills", "install", *options)
        assert done.code == 0 and str(base) in done.out and done.out.count("  installed\n") == 5, done
        assert {path.relative_to(base).as_posix() for path in base.rglob("*") if path.is_file()} == {f"{name}/SKILL.md" for name in NAMES}
        assert all((base / name / "SKILL.md").read_bytes() == (SKILLS / name / "SKILL.md").read_bytes() for name in NAMES)
        assert ("must be accepted again" in done.out) == (not options)
    for wrong in (("--global",), ("unop-connect", "--force"), ("install", "--global", "--dir", "x")):
        assert sandbox.cli("skills", *wrong).code != 0


def test_install_replaces_a_file_only_with_force(sandbox: Sandbox) -> None:
    base, other = sandbox.work / "mine", sandbox.work / "other.md"
    file, link = base / "unop-connect/SKILL.md", base / "unop-from-docs/SKILL.md"
    file.parent.mkdir(parents=True)
    link.parent.mkdir()
    file.write_text("mine", encoding="utf-8")
    other.write_text("other", encoding="utf-8")
    link.symlink_to(other)
    install = ("skills", "install", "--dir", str(base))
    done = sandbox.cli(*install)
    assert done.code == 0 and done.out.count("skipped") == 3 and done.out.count("  installed\n") == 3 and "--force" in done.out, done
    assert file.read_text(encoding="utf-8") == "mine" and link.is_symlink()
    done = sandbox.cli(*install, "--force")
    assert done.code == 0 and done.out.count("  replaced\n") == 2 and done.out.count("  up to date\n") == 3, done
    assert all((base / name / "SKILL.md").read_bytes() == (SKILLS / name / "SKILL.md").read_bytes() for name in NAMES)
    assert not link.is_symlink() and other.read_text(encoding="utf-8") == "other"


def test_each_command_in_a_skill_exists() -> None:
    commands = set(next(iter(build_parser()._subparsers._group_actions)).choices)  # type: ignore[union-attr, arg-type]
    for path in SKILLS.glob("*/SKILL.md"):
        text = path.read_text()
        assert set(re.findall(r"(?:`|^)unop ([a-z]+)", text, re.M)) <= commands, path
        assert set(re.findall(r"unop skills (unop-[a-z-]+)", text)) <= NAMES, path


def test_the_connection_of_the_skill_is_valid(sandbox: Sandbox) -> None:
    sandbox.policy.unlink(missing_ok=True)
    block = re.findall(r"```toml\n(.*?)```", (SKILLS / "unop-connect/SKILL.md").read_text(), re.S)[0]
    sandbox.workflow.write_text(f'# /// script\n# [tool.unop]\n# name = "x"\n{block}# ///\nfrom unop import Workflow\nwf = Workflow()\n\n'
                                '@wf.step("read")\nasync def read(ctx):\n    return (await ctx.request("tickets", "GET", "/v1/tickets/1")).body\n')
    result = sandbox.cli("check", "workflow.py")
    assert result.code == 0 and "env://TICKETS_KEY in X-Api-Key" in result.out, result


def test_the_three_files_of_the_skill_pass_the_check_and_a_dry_run(sandbox: Sandbox) -> None:
    """What the skill tells an assistant to write must work as it is. A person accepts it: here the test does."""
    sandbox.policy.unlink(missing_ok=True)
    text = (SKILLS / "unop-from-docs/SKILL.md").read_text()
    [code], [config], [fixtures] = (re.findall(rf"```{language}\n(.*?)```", text, re.S) for language in ("python", "toml", "json"))
    sandbox.workflow.write_text(code)
    (sandbox.work / "config.toml").write_text(config)
    (sandbox.work / "fixtures.json").write_text(fixtures)
    plan = sandbox.cli("check", "workflow.py")
    assert plan.code == 0 and "undo delete_note" in plan.out and "UNKNOWN" not in plan.out and "Problems" not in plan.out, plan
    dry = ("run", "workflow.py", "--dry-run", "--fixtures", "fixtures.json", "--json")
    assert sandbox.cli(*dry).code == 77  # an assistant cannot go past this
    sandbox.accept()
    done = sandbox.cli(*dry)
    assert done.code == 0 and json.loads(done.out)["output"] == {"id": "n1"}, done


def test_the_command_for_a_word_file_prints_its_text(sandbox: Sandbox) -> None:
    [command] = re.findall(r"`(python3 -c .*?) FILE`", (SKILLS / "unop-from-docs/SKILL.md").read_text())
    path = sandbox.work / "runbook.docx"
    with zipfile.ZipFile(path, "w") as file:
        file.writestr("word/document.xml", "<w:p><w:t>1. Look up the person</w:t></w:p><w:p><w:t>2. Büro</w:t></w:p>")
    done = subprocess.run([sys.executable, *shlex.split(command)[1:], str(path)], capture_output=True, text=True, encoding="utf-8", env=sandbox.env | {"PYTHONUTF8": "1"})
    assert done.returncode == 0 and "1. Look up the person" in done.stdout and "2. Büro" in done.stdout and "<" not in done.stdout, done
