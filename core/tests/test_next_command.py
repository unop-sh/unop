"""The command after exit code 77 is complete: it has the values of the user."""

import shlex
from pathlib import Path

import pytest

from unop.cli import main

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "vars"
# ///
from unop import Workflow

wf = Workflow()

@wf.step("read")
async def read(ctx) -> str:
    return ctx.vars["name"]
'''


@pytest.mark.parametrize("words", [["--var", "name=a b; c", "--var", "x=1"], ["--vars", "values.json"], ["--var", "name=a", "--dry-run", "--fixtures", "f.json"]])
def test_the_next_command_keeps_the_values(words: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "flow.py").write_text(FLOW)
    (tmp_path / "values.json").write_text('{"name": "a"}')
    (tmp_path / "f.json").write_text("{}")
    assert main(["run", "flow.py", *words]) == 77
    line = next(line for line in capsys.readouterr().err.splitlines() if "&& unop run" in line)
    assert shlex.split(line.split("&& ", 1)[1]) == ["unop", "run", "flow.py", *words]
