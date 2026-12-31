"""The seam folder:<name>: V01_CONTRACT.md section 3.8. A small reader, thus no installed plugin is necessary."""

import hashlib
from pathlib import Path

import pytest
from unop import folder, manifest
from unop.contracts import AgentFolder, FolderError, Rule, Skill

WORKFLOW = '# /// script\n# [tool.unop]\n# name = "w"\n{}# ///\n'
READER = '''
import hashlib
from unop.contracts import AgentFolder, FolderError
class Reader:
    def read(self, root, dirs):
        if "bad" in dirs:
            raise FolderError("bad: not safe")
        data = [(name, (root / name / "text").read_bytes()) for name in dirs]
        return AgentFolder(instructions=[text.decode() for _, text in data], files={name + "/text": hashlib.sha256(text).hexdigest() for name, text in data})
'''


@pytest.fixture
def work(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("unop.plugins.entry_points", lambda group: [])
    (home / "work").mkdir()
    return home / "work"


def plugin(work: Path, name: str = "small") -> None:
    directory = work.parent / ".config/unop/plugins" / name
    directory.mkdir(parents=True)
    (directory / "plugin.toml").write_text(f'[plugin]\nprovides = ["folder:{name}"]\nentrypoint = "reader_{name}:Reader"\n')
    (directory / f"reader_{name}.py").write_text(READER)


def load(work: Path, line: str = "") -> manifest.Manifest:
    (work / "workflow.py").write_text(WORKFLOW.format(line))
    return manifest.load(work / "workflow.py")


def test_without_a_folder_no_plugin_is_necessary(work: Path) -> None:
    assert load(work).folder == load(work, "# agent_dirs = []\n").folder == AgentFolder()


def test_a_folder_without_a_plugin_is_an_error(work: Path) -> None:
    with pytest.raises(manifest.ManifestError, match="agent folder mine. Install the package unop-agentdir"):
        load(work, '# agent_dirs = ["mine"]\n')
    (work / ".agents").mkdir()  # the default folder is not ignored
    with pytest.raises(manifest.ManifestError, match="agent folder .agents. Install the package unop-agentdir"):
        load(work)
    assert load(work, "# agent_dirs = []\n").folder == AgentFolder()


def test_the_files_are_a_part_of_the_digest(work: Path) -> None:
    plugin(work)
    plain = load(work).manifest_digest
    (work / ".agents").mkdir()
    (work / ".agents/text").write_text("one")
    first = load(work)
    (work / ".agents/text").write_text("two")
    second = load(work)
    assert (first.folder.instructions, second.folder.instructions) == (["one"], ["two"])
    assert len({plain, first.manifest_digest, second.manifest_digest}) == 3


def test_errors_of_the_reader_and_two_readers(work: Path) -> None:
    plugin(work)
    with pytest.raises(manifest.ManifestError, match="bad: not safe"):
        load(work, '# agent_dirs = ["bad"]\n')
    plugin(work, "other")
    with pytest.raises(manifest.ManifestError, match="two plugins read agent folders: folder:other and folder:small"):
        load(work, '# agent_dirs = ["mine"]\n')


def test_rules_and_skills(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()
    (tmp_path / "s/a.md").write_text("A")
    (tmp_path / "s/new.md").write_text("not accepted")
    found = AgentFolder(rules=[Rule("all", "ALL", ()), Rule("ts", "TS", (r".*\.ts",))], files={"s/a.md": hashlib.sha256(b"A").hexdigest()},
                        skills={"s": Skill("s", "Sort\n it.", "body", tmp_path / "s"), "mute": Skill("mute", "", "x", tmp_path)})
    assert folder.rules_for(found, []) == folder.rules_for(found, ["a.tsx"]) == ["ALL"] and folder.rules_for(found, ["./x/a.ts"]) == ["ALL", "TS"]
    assert folder.catalog(found) == "- s: Sort it."
    assert folder.read_skill(found, "s") == "body" and folder.read_skill(found, "s", "a.md") == "A"
    for name, file in (("mute", None), ("no", None), ("s", "new.md"), ("s", "../secret"), ("s", "/etc/hosts"), ("s", ".")):
        with pytest.raises(FolderError):
            folder.read_skill(found, name, file)
