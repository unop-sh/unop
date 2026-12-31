"""Change a setting in a TOML file or in the block of workflow.py. The text around it stays, and 'unop check' must accept the result before the file changes."""

import difflib
import json
import os
import shutil
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import tomlkit
from unop import policy
from unop.manifest import BLOCK, Manifest, authored, load, webhook

from .workspace import Rejected, Workspace

SKIP = {"node_modules", "__pycache__"}
EDIT = threading.Lock()  # shortcut: one change at a time for all workspaces, until the check of a change is too slow for that
type Change = Callable[[Any], None]


class Conflict(Rejected):
    """The file changed on disk, or 'unop check' refuses the new text."""


def toml(text: str, change: Change, *inside: str) -> str:
    """Return the new text. change gets a TOML document, then a plain dictionary: the two results are compared. inside is the path of the table that has the settings."""
    document: Any = tomlkit.parse(text)
    expected: Any = tomllib.loads(text)
    here, plain = document, expected
    try:
        for name in inside:
            here, plain = here[name], plain[name]
        change(here)
        change(plain)
    except (AttributeError, KeyError, IndexError, TypeError) as error:
        raise ValueError(f"the file has no such setting: {error}") from None
    result = tomlkit.dumps(document)
    if tomllib.loads(result) != expected:
        raise ValueError("this form cannot change the setting safely. Change it in the file")
    return result


def inline(source: str, change: Change) -> str:
    """Change [tool.unop] in the comment block at the top of workflow.py."""
    block = next(BLOCK.finditer(source))
    old = block["content"].splitlines()
    bare = [line[2:] if line.startswith("# ") else line[1:] for line in old]
    new = toml("\n".join(bare) + "\n", change, "tool", "unop").rstrip("\n").split("\n")
    lines: list[str] = []
    for tag, first, last, start, end in difflib.SequenceMatcher(None, bare, new, autojunk=False).get_opcodes():
        lines += old[first:last] if tag == "equal" else [f"# {line}" if line else "#" for line in new[start:end]]
    return source[:block.start("content")] + "".join(f"{line}\n" for line in lines) + source[block.end("content"):]


def free(manifest: Manifest) -> bool:
    """True if the operator rules cover this workflow: a new version runs without an acceptance."""
    used = {key: [name for item in manifest.tree() for name in item.data.get(key) or ()] for key in ("connections", "tools", "plugins")}  # type: ignore[union-attr]
    return webhook(manifest) is None and policy.covered(policy.load_operator_layers(policy.operator_policy_paths()), used)


def check(workspace: Workspace, manifest: Manifest, name: str, text: str, root_dir: Path | None = None, known: Iterable[str] | None = ()) -> tuple[Manifest, list[str]]:
    """Run 'unop check' on a copy that has the new text, and return its manifest and its problems. root_dir: copy this directory, which can have more packs. known: the problems that are there now. None: accept each problem of a plan, but no file that is not valid."""
    path = manifest.workflow_path
    shared = next((folder for folder in (path.parent, *path.parents) if (folder / "workspace.toml").is_file()), path.parent) if manifest.parent or manifest.packs else path.parent
    parent = root_dir or shared
    dirs: Any = manifest.data.get("agent_dirs")
    agent_dirs = [".agents"] if dirs is None else dirs
    with tempfile.TemporaryDirectory(prefix="unop-studio-") as temporary:
        root = Path(temporary).resolve()
        for folder, names, files in os.walk(root_dir or path.parent):
            names[:] = [item for item in names if not item.startswith(".") and item not in SKIP]
            for file in files:
                if file.endswith((".py", ".toml")):
                    target = root / Path(folder, file).relative_to(parent)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(Path(folder, file), target)
        if parent != path.parent:
            shutil.copyfile(parent / "workspace.toml", root / "workspace.toml")
        for source in (pack.file for item in manifest.tree() for pack in item.packs if pack.file):
            target = root / source.relative_to(parent)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        for base in {path.parent, parent}:
            for item in agent_dirs:
                if (base / item).is_dir() and (base / item).resolve().is_relative_to(base):
                    shutil.copytree(base / item, root / (base / item).relative_to(parent), symlinks=True, dirs_exist_ok=True)
        copied = root / path.relative_to(parent)
        copied.with_name(name).write_bytes(text.encode())
        child = workspace.command("check", str(copied), "--json")
        found = set(problems(child.out)) - {item.replace(str(parent), str(root)) for item in known or ()}
        if child.code and (not problems(child.out) or (found if known is not None else policy.invalid(authored(load(copied))))):
            raise Conflict(f"unop check refuses this change, so no file changed: {message(child.out, child.err)}".replace(str(root), str(parent)))
        after = load(copied)
        if free(after) and (commands(after) - commands(manifest) or commands(after) and not free(manifest)):
            raise Conflict("no file changed. The operator rules let this workflow run without an acceptance, thus a command of a hook changes only in the file itself")
        return after, [item.replace(str(root), str(parent)) for item in problems(child.out)]


def commands(manifest: Manifest) -> set[str]:
    """The programs that hooks start. A page must not be able to start a new one."""
    return {repr(hook.command) for item in manifest.tree() for _, hook in item.hooks if hook.command}


def problems(out: str) -> list[str]:
    try:
        return [str(item) for item in json.loads(out)["problems"]]
    except (ValueError, KeyError, TypeError):
        return []


def message(out: str, err: str) -> str:
    return "; ".join(problems(out)) or next((line[6:] for line in reversed(err.splitlines()) if line.startswith("unop: ")), "the command failed")


def write(file: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.")
    try:
        with os.fdopen(descriptor, "wb") as out:
            out.write(data)
        os.chmod(temporary, file.stat().st_mode & 0o777 if file.exists() else 0o644)
        os.replace(temporary, file)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
