"""unop init takes a path. The name of the workflow comes from the last part."""

from pathlib import Path

import pytest

from unop.cli import main


@pytest.mark.parametrize("target, file, name", [("my_flow.py", "my_flow.py", "my-flow"), ("sub/hello.py", "sub/hello.py", "hello"), ("sub/hello-audit", "sub/hello-audit/workflow.py", "hello-audit")])
def test_init_takes_a_path(target: str, file: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    for path in (target, str(tmp_path / "sub" / f"abs-{Path(target).name}")):
        assert main(["init", path]) == 0
    assert f'name = "{name}"' in (tmp_path / file).read_text()
    assert main(["check", file]) == 0
    assert main(["init", target]) == 1  # it never overwrites


@pytest.mark.parametrize("target", ["Bad.py", "1x.py", "a b", "..", ".py", ""])
def test_a_wrong_name_makes_nothing(target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["init", target]) == 1 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("target", ["new/deep/hello.py", "new/deep/hello"])
def test_init_makes_the_parent_directories(target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert main(["init", target]) == 0
    assert main(["check", target if target.endswith(".py") else f"{target}/workflow.py"]) == 0
    (tmp_path / "file").write_text("")
    for below in (Path("file"), Path("file/more")):  # a file is in the place of a directory
        capsys.readouterr()
        assert main(["init", f"{below}/{Path(target).name}"]) == 1
        assert f"unop: {below}: " in capsys.readouterr().err
    assert (tmp_path / "file").read_text() == ""
