"""Install plugins from Git to ~/.config/unop/plugins/<name>/. This module never imports plugin code.

shortcut: Python dependencies of a plugin are not installed. A plugin that needs them is a package with an entry point.
"""

import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Iterator
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from . import system
from .plugins import GROUP, PluginError, discover

RECORD = ".git/unop.json"  # below .git, so it is not a change of the working tree
KINDS = "runner|connection|secret|approval|events|session|tools|trigger|executor|storage|folder|oauth_presets|compress|archive"
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.symlinks=true",
       "-c", "submodule.recurse=false", "-c", "credential.interactive=false")
# This file has priority over each .gitattributes. Files stay as they are in the commit, and no filter program (for example LFS) runs.
ATTRIBUTES = "* -filter -text -ident !working-tree-encoding\n"
MAX_SECONDS, MAX_BYTES, MAX_FILES = 300, 512 * 1024 * 1024, 50_000  # for one git command, and for the clone with its files
REF = re.compile(r"\w[\w./+-]*", re.A)
HOST = r"[A-Za-z0-9][\w.-]*"
# A page of a forge: REPOSITORY/-/KIND/REST, or OWNER/NAME/KIND/REST.
PAGE = re.compile(r"(/.+?(?=/-/)|/[^/]+/[^/]+)(?:/-)?/(tree|src/(?:branch|tag|commit)|commit|tags|releases(?:/tag)?|blob|raw)/(.+)")


class Source(NamedTuple):
    url: str
    ref: str | None = None
    subdirectory: str = ""
    tail: str = ""  # REF/FOLDER of a page URL. Only the refs of the repository show where REF ends.

    def __str__(self) -> str:
        return self.url + (f"/-/tree/{self.tail}" if self.tail else "") + (f"@{self.ref}" if self.ref else "") + (
            f"#subdirectory={self.subdirectory}" if self.subdirectory else "")


def root() -> Path:
    return Path.home() / ".config/unop/plugins"


def _too_large(path: Path) -> bool:
    size = count = 0
    for directory, directories, files in os.walk(path):
        for name in (*directories, *files):
            count += 1
            with contextlib.suppress(OSError):  # git deleted it
                size += os.lstat(os.path.join(directory, name)).st_size
            if size > MAX_BYTES or count > MAX_FILES:
                return True
    return False


def _git(*args: str, cwd: Path | None = None, bound: Path | None = None) -> str:
    """Run git without a prompt. Stop it after MAX_SECONDS, or when the directory `bound` is too large.

    shortcut: the size is measured two times each second, so a fast server can go above it for a moment. Use a disk quota if that matters."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_") or key.startswith("GIT_SSH")}
    env |= {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS_REQUIRE": "never", "GIT_ALLOW_PROTOCOL": "https:ssh:file"}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            process = subprocess.Popen([*GIT, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, **system.GROUP)
        except FileNotFoundError:
            raise PluginError("git is not installed") from None
        end = time.monotonic() + MAX_SECONDS
        try:
            while process.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(0.5)
                if time.monotonic() > end:
                    raise PluginError(f"git {args[0]} took more than {MAX_SECONDS} seconds")
                if max(os.fstat(out.fileno()).st_size, os.fstat(err.fileno()).st_size) > MAX_BYTES or (bound and _too_large(bound)):
                    raise PluginError(f"the repository is too large. The limits are {MAX_BYTES} bytes and {MAX_FILES} files")
        finally:
            if process.poll() is None:
                system.stop_tree(process.pid)
                process.wait()
        if process.returncode:
            err.seek(max(0, err.seek(0, os.SEEK_END) - 500))
            text = re.sub(r"://[^/@\s]+@", "://", err.read().decode(errors="replace").strip())
            # The server can write to this text. It must not control the terminal.
            raise PluginError(f"git {args[0]} failed: {''.join(c if c.isprintable() or c == chr(10) else '?' for c in text)}")
        out.seek(0)
        return out.read().decode(errors="replace").strip()


def _ref(ref: str) -> str:
    if not REF.fullmatch(ref):
        raise PluginError(f"{ref!r} is not a Git ref")
    return ref


def _subdirectory(text: str) -> str:
    """Return a relative path in the repository, with / between its parts."""
    text = text.rstrip("/")
    if not text.isprintable() or re.search(r"[\\:]", text) or any(part.lower() in ("", ".", "..", ".git") for part in text.split("/")):
        raise PluginError(f"{text!r} is not a directory in the repository")
    return text


def parse(source: str, ref: str | None = None) -> Source:
    """Read a pasted source: a Git URL, user@host:path, host/owner/name, a page URL of a tag, commit, or folder, or a local path.

    @REF and #subdirectory=PATH can follow. No error shows the source, because it can contain a credential."""
    source = source.strip()
    if not source or len(source) > 2000 or source.startswith("-") or "::" in source or " " in source or not source.isprintable():
        raise PluginError("the source is not a Git URL or a path")
    if ref is not None:
        _ref(ref)
    if "://" not in source and os.path.exists(local := os.path.expanduser(source)):
        return Source(str(Path(local).resolve()), ref)
    base, hash, fragment = source.partition("#")
    if hash and not fragment.startswith("subdirectory="):
        raise PluginError("after # the source can only have subdirectory=PATH")
    subdirectory = _subdirectory(unquote(fragment.removeprefix("subdirectory="))) if hash else ""
    scheme = ""
    if "://" in base:
        try:
            parts = urlsplit(base.removeprefix("git+"))
        except ValueError:
            raise PluginError("the source is not a Git URL") from None
        scheme, user = parts.scheme, parts.netloc.rpartition("@")[0]
        if scheme not in ("https", "ssh", "file"):
            raise PluginError("this transport is not allowed. Use https or ssh")
        if ":" in user or (user and scheme != "ssh"):
            raise PluginError("the URL has a credential. Use a Git credential helper or ssh")
        if "?" in base:
            raise PluginError("remove the ? and the text after it from the URL")
        if not re.fullmatch("" if scheme == "file" else rf"(\w[\w.-]*@)?{HOST}(:\d{{1,5}})?", parts.netloc, re.A):
            raise PluginError("the URL has no correct host name")
        start, path = f"{scheme}://{parts.netloc}", parts.path
    elif match := re.fullmatch(rf"(\w[\w.-]*@{HOST}:)([^:-][^:]*)", base, re.A):
        start, path = match.groups()
    else:
        start, path = "", base
    path = path.rstrip("/")
    if not start and re.search("@.*:", path):  # for example, user:password@host:path
        raise PluginError("the source is not a Git URL")
    if match := re.fullmatch(r"(.*[^/])@([^@]*)", path):  # /@owner/name has no ref
        if ref not in (None, match[2]):
            raise PluginError("the source has one ref, and --ref has a different one")
        path, ref = match[1], _ref(match[2])
    if not start:
        if os.path.exists(local := os.path.expanduser(path)):
            return Source(str(Path(local).resolve()), ref, subdirectory)
        if not (match := re.fullmatch(rf"({HOST}\.[A-Za-z]{{2,}})(/[^/]+/.+)", path, re.A)):
            raise PluginError("the source is not a Git URL, and it is not a path that exists")
        scheme, start, path = "https", f"https://{match[1]}", match[2]
    if scheme == "https" and not path.endswith(".git") and (page := PAGE.fullmatch(path)):
        path, kind, tail = page[1], page[2], unquote(page[3])
        if kind in ("blob", "raw"):
            raise PluginError("the URL shows a file. Use the URL of its folder")
        if ref or not tail.isprintable():
            raise PluginError("the URL of a page has its own ref. Use the URL of the repository with @REF or --ref")
        if "/" in tail and (kind == "tree" or kind.startswith("src/")):
            if subdirectory:
                raise PluginError("the URL of a page has its own folder. Use the URL of the repository with @REF#subdirectory=PATH")
            return Source(start + path, tail=tail)
        ref = _ref(tail)
    return Source(start + path, ref, subdirectory)


def _directory(name: str) -> Path:
    """The directory of an installed plugin. It must be a real directory directly below the plugin directory."""
    path = root() / name
    if not re.fullmatch(r"\w[\w.-]*", name, re.A) or path.is_symlink() or not path.is_dir():
        raise PluginError(f"no installed plugin {name}")
    return path


def _free(location: str) -> Path:
    """The directory for a new plugin. The last part of its URL or subdirectory is its name."""
    name = re.split(r"[/:]", location.rstrip("/"))[-1].removesuffix(".git")
    if not re.fullmatch(r"\w[\w.-]*", name, re.A):
        raise PluginError(f"{name!r} is not a plugin name")
    path = root() / name
    if path.exists() or path.is_symlink():
        raise PluginError(f"plugin {name} is installed. Use update or remove")
    return path


def _provides(directory: Path) -> list[str]:
    file = directory / "plugin.toml"
    if file.is_symlink() or not file.is_file():
        package = (directory / "pyproject.toml").is_file()
        raise PluginError("the directory has no plugin.toml" + (". It is a Python package. Install it with pip or uv" if package else ""))
    try:
        plugin = tomllib.loads(file.read_text(encoding="utf-8"))["plugin"]
        provides, entrypoint = plugin["provides"], plugin["entrypoint"]
    except (KeyError, TypeError, ValueError) as error:
        raise PluginError(f"plugin.toml: {error!r}") from error
    if not isinstance(provides, list) or not provides or not all(
            isinstance(id, str) and re.fullmatch(rf"({KINDS}):[a-z0-9][a-z0-9_+.-]*", id) for id in provides):
        raise PluginError('plugin.toml: provides needs IDs such as "runner:example"')
    if not isinstance(entrypoint, str) or not re.fullmatch(r"[\w.]+:[\w.]+", entrypoint):
        raise PluginError('plugin.toml: entrypoint needs the form "module:Class"')
    return provides


def _commit(clone: Path, ref: str) -> str | None:
    """The commit of a branch, a tag, or a commit ID. A full commit ID is never the name of a branch or a tag."""
    if not REF.fullmatch(ref):
        return None
    names = [ref] if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref) else [f"refs/remotes/origin/{ref}", f"refs/tags/{ref}", ref]
    found = set()
    for name in names:
        with contextlib.suppress(PluginError):
            found.add(_git("rev-parse", "--verify", "--quiet", "--end-of-options", name + "^{commit}", cwd=clone))
    if len(found) > 1:
        raise PluginError(f"{ref} is a branch and a tag with different commits. Use refs/tags/{ref} or origin/{ref}")
    return found.pop() if found else None


def _resolve(clone: Path, source: Source) -> tuple[str, str | None, str]:
    """Return the commit, the ref, and the subdirectory."""
    ref, subdirectory = source.ref, source.subdirectory
    if source.tail:
        parts = source.tail.split("/")
        splits = [("/".join(parts[:end]), "/".join(parts[end:])) for end in range(1, len(parts) + 1)]
        found = [split for split in splits if _commit(clone, split[0])]
        if len(found) != 1:
            raise PluginError(f"{len(found)} refs agree with {source.tail}. Use the URL of the repository with @REF#subdirectory=PATH")
        ref, subdirectory = found[0][0], _subdirectory(found[0][1]) if found[0][1] else ""
    commit = _commit(clone, ref or "HEAD")
    if not commit:
        raise PluginError(f"{source.url} has no ref {ref or 'HEAD'}")
    if ref and commit.startswith(ref.lower()):
        if len(ref) < 7:
            raise PluginError(f"{ref} is too short for a commit. Use the full commit ID")
        ref = commit  # a short ID can become ambiguous before the next update
    return commit, ref, subdirectory


@contextlib.contextmanager
def _clone(source: Source) -> Iterator[Path]:
    """Clone outside the plugin directory, so that discovery cannot find an unchecked plugin."""
    root().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root().parent, prefix=".plugin-") as temporary:
        # The names are random: a symlink such as ../new/x must not look like a link that stays in the plugin.
        clone, plugin = Path(temporary, secrets.token_hex(8)), Path(temporary, secrets.token_hex(8))
        _git("clone", "--quiet", "--template=", "--no-recurse-submodules", "--no-checkout", "--", source.url, str(clone), bound=Path(temporary))
        (clone / ".git/info").mkdir(exist_ok=True)
        (clone / ".git/info/attributes").write_text(ATTRIBUTES, encoding="utf-8")
        commit, ref, subdirectory = _resolve(clone, source)
        _git("checkout", "--quiet", "--detach", commit, "--", cwd=clone, bound=Path(temporary))
        directory = clone / subdirectory
        if not directory.is_dir() or directory.resolve() != clone.resolve() / subdirectory:  # a symlink is not a directory of the repository
            raise PluginError(f"the repository has no directory {subdirectory}")
        if subdirectory:
            (clone / ".git").rename(directory / ".git")
            _git("read-tree", f"{commit}:{subdirectory}", cwd=directory)  # the index has only the files of the plugin
        directory.rename(plugin)
        _refuse_symlinks(plugin)
        (plugin / RECORD).write_text(json.dumps({"source": source.url, "ref": ref, "commit": commit, "subdirectory": subdirectory}), encoding="utf-8")
        yield plugin


def _refuse_symlinks(plugin: Path) -> None:
    """Refuse a symlink that leaves the plugin, or that has no target."""
    for path in plugin.rglob("*"):
        if path.is_symlink():
            try:
                stays = not os.path.isabs(os.readlink(path)) and path.resolve(strict=True).is_relative_to(plugin.resolve())
            except (OSError, RuntimeError):  # no target, or a loop
                stays = False
            if not stays:
                raise PluginError(f"the symlink {str(path.relative_to(plugin))!r} leaves the plugin, or has no target")


def _refuse_conflict(provides: list[str], own: list[str]) -> None:
    if taken := sorted((set(provides) & set(discover())) - set(own)):
        raise PluginError(f"an installed plugin provides {taken[0]}")


def add(source: str, *, ref: str | None = None) -> Path:
    """Clone, check, and then install. Return the plugin directory."""
    parsed = parse(source, ref)
    if not parsed.tail:
        _free(parsed.subdirectory or parsed.url)  # before the download
    with _clone(parsed) as clone:
        path = _free(record(clone)["subdirectory"] or parsed.url)
        _refuse_conflict(_provides(clone), [])
        clone.rename(path)
    return path


def record(path: Path) -> dict[str, Any]:
    """The source, ref, commit, and subdirectory of an installed plugin."""
    found: dict[str, Any] = {"subdirectory": ""} | json.loads((path / RECORD).read_text(encoding="utf-8"))
    return found


def remove(name: str) -> None:
    """Delete the directory of the plugin, also with local changes. The caller confirms."""
    shutil.rmtree(_directory(name))


def update(name: str) -> Path:
    """Replace the plugin with the current commit of its source and ref."""
    path = _directory(name)
    try:
        old = record(path)
    except (OSError, ValueError):
        raise PluginError(f"unop did not install {name}. Update it with git") from None
    if _changed(path):
        raise PluginError(f"plugin {name} has local changes. Commit them to its source, or remove the plugin")
    source = parse(old["source"], old["ref"])
    with _clone(source._replace(subdirectory=old["subdirectory"] and _subdirectory(old["subdirectory"]))) as clone:
        _refuse_conflict(_provides(clone), _provides(path))
        path.rename(clone.with_name("old"))
        try:
            clone.rename(path)
        except BaseException:  # also Ctrl-C
            clone.with_name("old").rename(path)
            raise
    return path


def _changed(path: Path) -> bool:
    """True for local files and for commits that the source does not have. Bytecode is not a change.

    Ignored files count, because an update deletes them."""
    installed, files = record(path), ("--", ".", ":(exclude,glob)**/__pycache__/**")
    return bool(_git("diff", "--name-only", "--no-ext-diff", f"{installed['commit']}:{installed['subdirectory']}", *files, cwd=path)
                or _git("ls-files", "--others", *files, cwd=path)) or _git("rev-parse", "HEAD", cwd=path) != installed["commit"]


def packages() -> list[dict[str, Any]]:
    """Each installed Python package that provides plugins, with the keys of listing()."""
    found: dict[str, list[str]] = {}
    for point in entry_points(group=GROUP):
        found.setdefault(point.dist.name if point.dist else point.module, []).append(point.name)
    return [{"name": name, "provides": sorted(set(ids)), "source": "package", "ref": None, "commit": None, "changed": None, "problem": None}
            for name, ids in sorted(found.items())]


def listing() -> list[dict[str, Any]]:
    """Each plugin directory with name, provides, source, ref, commit, changed, and problem. One from Git also has subdirectory."""
    rows: list[dict[str, Any]] = []
    for path in sorted(root().glob("*")):
        if not path.is_dir():
            continue
        row: dict[str, Any] = {"name": path.name, "provides": [], "source": None, "ref": None, "commit": None,
                               "changed": None, "problem": None}
        try:
            row["provides"] = _provides(path)
            if (path / RECORD).is_file():
                row |= record(path)
                row["changed"] = _changed(path)
        except (PluginError, ValueError) as error:
            row["problem"] = str(error)
        rows.append(row)
    return rows
