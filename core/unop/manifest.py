"""Static PEP 723 and TOML parser. It never executes the workflow."""

import contextlib
import hashlib
import json
import math
import os
import re
import shlex
import sys
import tomllib
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import ValidationError

from . import folder as folders
from .contracts import AgentFolder, FolderError, Json
from .hooks import Hook, from_folder, parse
from .packs import Alias, Pack, PackError, expand
from .plugins import limited
from .policy import Layer
from .routes import RouteTable

BLOCK = re.compile(r"(?m)^# /// script$\s(?P<content>(?:^#(?:| .*)$\s)+)^# ///$")


def is_workflow(source: bytes) -> bool:
    """True if the '# /// script' block has [tool.unop], also if it is broken, or needs the package unop. A program that lists workflows uses this, and load() then finds each error."""
    text = source.decode(errors="replace").replace("\r\n", "\n")
    return bool(re.search(r"(?m)^# /// script", text) and re.search(r"(?m)^# \[tool\.unop[\].]", text)) or any(
        re.search(r"""["']unop\s*(?:\[[^\]]*\]\s*)?["'<>=!~;@]""", block) for block in BLOCK.findall(text))


class ManifestError(Exception):
    """The manifest is absent or is not valid TOML."""


class Manifest(NamedTuple):
    workflow_path: Path
    name: str
    data: Mapping[str, Json]  # the [tool.unop] table, merged with config.toml
    manifest_digest: str
    code_digest: str
    inline: Mapping[str, Json] = {}  # the [tool.unop] table alone: the workflow layer
    config: Mapping[str, Json] = {}  # config.toml alone: the workspace layer
    parent: Mapping[str, Json] = {}  # workspace.toml of the nearest parent directory
    subflows: Mapping[str, "Manifest"] = {}
    folder: AgentFolder = AgentFolder()
    hooks: Sequence[tuple[Path, Hook]] = ()  # with the directory in which the hook runs
    routes: Sequence[RouteTable] = ()
    packs: Sequence[Pack] = ()
    aliases: Sequence[Alias] = ()

    def tree(self) -> list["Manifest"]:
        """This manifest and the manifests of all subflows."""
        return [self, *(item for child in self.subflows.values() for item in child.tree())]


def _number(value: float) -> str:
    """Format a float as ECMAScript does (RFC 8785 section 3.2.2.3)."""
    if not math.isfinite(value):
        raise ValueError("NaN and infinity are not valid JSON")
    if value == 0:
        return "0"
    sign, digits, exponent = Decimal(repr(value)).normalize().as_tuple()
    assert isinstance(exponent, int)
    text, point = "".join(map(str, digits)), len(digits) + exponent
    if len(text) <= point <= 21:
        body = text + "0" * (point - len(text))
    elif 0 < point <= 21:
        body = f"{text[:point]}.{text[point:]}"
    elif -6 < point <= 0:
        body = "0." + "0" * -point + text
    else:
        body = text[0] + (f".{text[1:]}" if len(text) > 1 else "") + f"e{point - 1:+d}"
    return "-" * sign + body


def canonical(value: Json) -> str:
    """Return RFC 8785 JCS text. shortcut: integers above 2**53 keep all digits; RFC 8785 rounds them."""
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, Mapping):
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))
        return "{" + ",".join(f"{canonical(key)}:{canonical(value[key])}" for key in keys) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(map(canonical, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


def digest(tag: str, value: Json) -> str:
    """Return hex sha256("unop/v1/" + tag + NUL + JCS(value)). Reject NaN and infinity with ValueError."""
    return hashlib.sha256(f"unop/v1/{tag}\0{canonical(value)}".encode()).hexdigest()


def _toml(text: str, source: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ManifestError(f"{source}: {error}") from error


def _workspace(directory: Path) -> tuple[dict[str, Any], Path]:
    """Read the nearest workspace.toml. Stop at a repository root or at HOME."""
    for folder in (directory, *directory.parents):
        if folder == Path.home():
            break
        file = folder / "workspace.toml"
        if file.is_file():
            if sys.platform != "win32" and file.stat().st_uid != os.getuid():  # Windows has no owner here
                raise ManifestError(f"{file} has a different owner")
            data = _toml(file.read_text(encoding="utf-8"), file)
            if wrong := {"name", "workflow", "subflows", "webhook"} & data.keys():
                raise ManifestError(f"{file}: {sorted(wrong)[0]} is not permitted here")
            return data, folder
        if (folder / ".git").exists():
            break
    return {}, directory


def _sidecar(path: Path, key: str) -> list[Any]:
    """Read hooks.toml or routes.toml beside the workflow."""
    file = path.with_name(f"{key}.toml")
    data = _toml(file.read_text(encoding="utf-8"), file) if file.exists() else {}
    if data.keys() - {key} or not isinstance(data.get(key, []), list):
        raise ManifestError(f"{file}: only [[{key}]] is permitted here")
    return list(data.get(key, []))


def _scripts(hooks: Sequence[tuple[Path, Hook]], root: Path) -> dict[str, str]:
    """Digests of the files that hook commands name, with their place from root: two folders can have a script with one name. shortcut: a file that such a script reads is not included."""
    found = {}
    for directory, hook in hooks:
        try:
            words = shlex.split(hook.command) if isinstance(hook.command, str) else hook.command or []
        except ValueError:
            words = str(hook.command).split()
        for word in words:
            with contextlib.suppress(OSError, ValueError):  # a word can be code, thus not a possible file name
                if (directory / word).is_file() and (directory / word).resolve().is_relative_to(directory):
                    found[os.path.relpath(directory / word, root)] = hashlib.sha256((directory / word).read_bytes()).hexdigest()
    return found


def _subflows(path: Path, table: Any, seen: tuple[Path, ...]) -> dict[str, Manifest]:
    found = {}
    for name, target in table.items() if isinstance(table, dict) else ():
        child = (path.parent / str(target)).resolve()
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or not child.is_relative_to(path.parent):
            raise ManifestError(f"{path}: subflow {name} must be a file below {path.parent}")
        if child in seen:
            raise ManifestError(f"{path}: subflow {name} makes a cycle")
        found[name] = load(child, seen)
        budget = found[name].data.get("budget")
        if isinstance(budget, dict) and "max_seconds" in budget:
            raise ManifestError(f"{child}: max_seconds is not available in a subflow. Set it in the parent")
        if any(hook.on in ("run.start", "run.end") and hook.source != "workspace.toml" for _, hook in found[name].hooks):
            raise ManifestError(f"{child}: run.start and run.end hooks are not available in a subflow. Use step hooks")
    return found


def webhook(manifest: Manifest) -> tuple[str, str] | None:
    """The name in the address and the secret_ref of an enabled webhook."""
    table = manifest.data.get("webhook")
    if not isinstance(table, dict) or table.get("enabled") is not True:
        return None
    return str(table.get("name") or manifest.name), str(table.get("secret_ref"))


def authored(manifest: Manifest) -> list[Layer]:
    """The layers that the author wrote, widest first."""
    parent = [Layer("parent", manifest.parent)] if manifest.parent else []
    return [*parent, Layer("workspace", manifest.config), Layer("workflow", manifest.inline)]


class Source(NamedTuple):
    """The files of a workflow before their packs, subflows, and hooks."""

    inline: dict[str, Any]
    config: dict[str, Any]
    parent: dict[str, Any]
    workspace: Path  # the directory of workspace.toml, or of the workflow
    code: bytes


def read(path: Path) -> Source:
    """Read the inline manifest, config.toml, and workspace.toml. This loads no plugin."""
    try:
        source = path.read_bytes()
    except OSError as error:
        raise ManifestError(f"{path}: {error.strerror}") from error
    blocks = BLOCK.findall(source.decode().replace("\r\n", "\n"))
    if len(blocks) != 1:
        raise ManifestError(f"{path}: expected one '# /// script' block, found {len(blocks)}")
    script = _toml("".join(line[2:] if line.startswith("# ") else line[1:]
                           for line in blocks[0].splitlines(keepends=True)), path)
    inline = script.get("tool", {}).get("unop", {})
    config_path = path.with_name("config.toml")
    config = _toml(config_path.read_text(encoding="utf-8"), config_path) if config_path.exists() else {}
    if config and not isinstance(config.get("workflow"), dict):
        raise ManifestError(f"{config_path}: the [workflow] table is missing")
    return Source(inline, config, *_workspace(path.parent), source)


def load(workflow: Path, seen: tuple[Path, ...] = ()) -> Manifest:
    """Parse the inline manifest, the optional config.toml in the same directory, workspace.toml, and the subflows."""
    path = workflow.resolve()
    inline, config, parent, workspace, source = read(path)
    rules = [Layer("parent", parent), Layer("workspace", config), Layer("workflow", inline)]  # a pack or a folder reader can be a plugin
    try:  # each layer gets the connections of its packs here, thus the policy, the digests, and the plan see them
        with limited(rules):
            layers, used, aliases = expand([("workspace.toml", workspace, parent), ("config.toml", path.parent, config), (path.name, path.parent, inline)], workspace)
    except (PackError, OSError) as error:
        raise ManifestError(f"{path}: {error}") from error
    parent, config, inline = layers
    data = parent | config | inline  # values: the narrower scope wins. Authority: policy.py intersects the tables.
    for table in ("vars", "connections", "plugins", "custom", "subflows", "models"):
        if merged := [layer[table] for layer in (parent, config, inline) if isinstance(layer.get(table), dict)]:
            data[table] = {key: value for layer in merged for key, value in layer.items()}
    with limited(rules):  # also for each subflow
        subflows = _subflows(path, data.get("subflows"), (*seen, path))
    more = {key: _sidecar(path, key) for key in ("hooks", "routes")}
    dirs = data.get("agent_dirs")
    if dirs is not None and not (isinstance(dirs, list) and all(isinstance(item, str) for item in dirs)):
        raise ManifestError(f"{path}: agent_dirs is not a list of names")
    base = path.parent
    if "agent_dirs" in parent and "agent_dirs" not in config | inline:
        base, dirs = workspace, [] if seen else dirs  # a subflow without a folder uses the folder of its parent
    try:
        with limited(rules):
            folder = folders.read(base, dirs)
        hooks = [*((workspace, hook) for hook in parse(parent.get("hooks", []), "workspace.toml")),
                 *((base, hook) for hook in from_folder(folder.hooks)),
                 *((path.parent, hook) for source, tables in (("hooks.toml", more["hooks"]), ("config.toml", config.get("hooks", [])),
                                                              (path.name, inline.get("hooks", []))) for hook in parse(tables, source))]
        routes = [RouteTable.model_validate(item) for item in
                  [*inline.get("routes", []), *config.get("routes", []), *more["routes"], *parent.get("routes", [])]]
        if folder.mcp and any(str(tool).startswith("mcp__") for tool in data.get("tools") or ()):
            table = data.get("plugins", {}).get("mcp", {})  # an operator table [plugins.mcp] still replaces all of this
            if not {"servers", "config"} & table.keys():
                data["plugins"] = data.get("plugins", {}) | {"mcp": table | {"servers": dict(folder.mcp)}}
    except ValidationError as error:  # one line: a caller such as a web page shows only the first
        raise ManifestError(f"{path}: " + "; ".join(f"{'.'.join(map(str, (error.title, *item['loc'])))}: {item['msg']}" for item in error.errors())) from error
    except (FolderError, AttributeError, TypeError, ValueError) as error:
        raise ManifestError(f"{path}: {error}") from error
    parts: dict[str, Any] = {"config": config, "inline": inline}
    if parent:
        parts["parent"] = parent
    if used:
        parts["packs"] = [[pack.ref, pack.digest] for pack in used]
    if folder.files:
        parts["folder"] = dict(folder.files)
    if scripts := _scripts(hooks, path.parent):
        parts["scripts"] = scripts
    parts |= {key: tables for key, tables in more.items() if tables}
    if subflows:
        parts["subflows"] = {key: [child.manifest_digest, child.code_digest] for key, child in subflows.items()}
    name = inline.get("name") or config.get("workflow", {}).get("name") or path.stem
    try:
        found = digest("manifest", parts)
    except (TypeError, ValueError) as error:
        raise ManifestError(f"{path}: a value is a date, inf, or nan. Write a date as text, and use a finite number") from error
    return Manifest(path, str(name), data, found, hashlib.sha256(source).hexdigest(), inline, config,
                    parent, subflows, folder, hooks, routes, used, aliases)
