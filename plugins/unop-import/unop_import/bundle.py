"""One file with a complete workflow: its code, its connections, its fixtures, and a SHA-256 of each file. The same workflow gives the same bytes."""

import hashlib
import json
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from unop.manifest import ManifestError, load

from .ir import ImportProblem
from .scrub import KNOWN

FORMAT, INDEX = "unop-bundle/1", "bundle.json"
MAX_FILE, MAX_FILES = 16 * 1024 * 1024, 1000
WANTED = ("workflow.py", "config.toml", "fixtures.json", "README.md", "MIGRATION_REPORT.md")


def pack(workflow: Path, out: Path) -> str:
    """Write the bundle. Return its digest."""
    try:
        manifest = load(workflow)
    except (ManifestError, OSError) as error:
        raise ImportProblem(str(error)) from error
    root, used = manifest.workflow_path.parent, manifest.config.get("packs")
    found = {workflow.name, *WANTED, *(str(name) for name in (used if isinstance(used, list) else []) if not str(name).startswith("pack:"))} - ({"workflow.py"} - {workflow.name})
    found |= {str(path.relative_to(root)) for path in root.glob("unop-scripts/*.sh")}
    content = {}
    for name in sorted(found):
        path = root / name
        if path.is_file():
            if not path.resolve().is_relative_to(root):
                raise ImportProblem(f"{name} is outside of the folder of the workflow. A bundle has only files of this folder")
            content[name] = path.read_bytes()
            if KNOWN.search(content[name].decode("utf-8", "replace")):
                raise ImportProblem(f"{name} has a text that looks like a secret. Write a reference such as env://NAME there")
    index = {"format": FORMAT, "name": manifest.name, "workflow": workflow.name, "code_digest": manifest.code_digest, "manifest_digest": manifest.manifest_digest, "files": {name: hashlib.sha256(data).hexdigest() for name, data in content.items()}}
    index["digest"] = _digest(index)
    with out.open("xb") as file, zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in {INDEX: (json.dumps(index, indent=2) + "\n").encode(), **content}.items():
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type, entry.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
            archive.writestr(entry, data)
    return str(index["digest"])


def unpack(source: Path, out: Path, write: Callable[[Path, dict[str, str]], None]) -> tuple[str, str]:
    """Check each file of the bundle, then write them. The digest shows a damaged file. It does not show who made the bundle."""
    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES or sum(entry.file_size for entry in entries) > MAX_FILE:
                raise ImportProblem(f"{source.name} is too large")
            content = {entry.filename: archive.read(entry) for entry in entries}
        index: Any = json.loads(content.pop(INDEX))
        texts = {name: data.decode() for name, data in content.items()}
        good = index["format"] == FORMAT and index["files"] == {name: hashlib.sha256(data).hexdigest() for name, data in content.items()} and index["digest"] == _digest(index)
    except (KeyError, TypeError, ValueError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
        raise ImportProblem(f"{source.name} is not a bundle of unop-import") from error
    if not good:
        raise ImportProblem(f"{source.name} is damaged: a file does not have the digest of the bundle")
    for name in texts:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
            raise ImportProblem(f"{source.name} has a file outside of its folder")
    write(out, texts)
    return str(index["name"]), str(index["digest"])


def _digest(index: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps({key: value for key, value in index.items() if key != "digest"}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
