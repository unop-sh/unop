"""Agent folders: V01_CONTRACT.md section 3.8. A plugin folder:<name> reads the formats. Core uses the result only."""

import hashlib
import posixpath
import re
from collections.abc import Iterable, Sequence
from pathlib import Path

from . import plugins
from .contracts import AgentFolder, FolderError, FolderReader

DEFAULT_DIR = ".agents"
KIND = "folder:"


def read(root: Path, dirs: Sequence[str] | None) -> AgentFolder:
    """dirs=None: .agents, if it exists. A folder without a plugin is an error: its rules and hooks must not disappear silently."""
    if dirs is None:
        dirs = [DEFAULT_DIR] if (root / DEFAULT_DIR).is_dir() else []
    if not dirs:
        return AgentFolder()
    try:
        names = [name for name in plugins.discover() if name.startswith(KIND)]
        if len(names) > 1:
            raise FolderError(f"two plugins read agent folders: {' and '.join(names)}. Remove one of them")
        if not names:
            raise FolderError(f"no installed plugin reads the agent folder {dirs[0]}. Install the package unop-agentdir, "
                              "or set agent_dirs = [] to use no folder")
        reader: FolderReader = plugins.load(names[0])()
    except plugins.PluginError as error:
        raise FolderError(str(error)) from error
    return reader.read(root.resolve(), dirs)


def catalog(folder: AgentFolder) -> str:
    """One line for each skill that the agent can select."""
    return "\n".join(f"- {skill.name}: {' '.join(skill.description.split())}"
                     for skill in folder.skills.values() if skill.description)


def read_skill(folder: AgentFolder, name: str, file: str | None = None) -> str:
    """The text of a skill, or of one file of the skill, for the agent. The file must be the file that was accepted."""
    skill = folder.skills.get(name)
    if skill is None or not skill.description:
        raise FolderError(f"no skill {name}")
    if file is None:
        return skill.body
    path = skill.root / posixpath.normpath(file)
    if not path.is_relative_to(skill.root) or not path.resolve().is_relative_to(skill.root.resolve()) or not path.is_file():
        raise FolderError(f"skill {name} has no file {file}")
    data = path.read_bytes()
    value = hashlib.sha256(data).hexdigest()
    if not any(value == known and path.as_posix().endswith(f"/{key}") for key, known in folder.files.items()):
        raise FolderError(f"skill {name}: {file} changed after the start of the run")
    try:
        return data.decode()
    except UnicodeDecodeError as error:
        raise FolderError(f"skill {name}: {file} is not text") from error


def rules_for(folder: AgentFolder, read_files: Iterable[str]) -> list[str]:
    """The rules without paths, and the rules with a path that matches a file. Files are relative to the workflow directory."""
    files = [posixpath.normpath(file) for file in read_files]
    return [rule.text for rule in folder.rules if not rule.paths or any(
        re.fullmatch(pattern, file, re.S) for pattern in rule.paths for file in files)]
