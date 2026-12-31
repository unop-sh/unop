"""Plugins and guardrails of one workflow: what can load, who switched it off, and a switch for the two files that belong to the workflow.

Nothing here changes a file of the operator or workspace.toml, and the answers have names of secrets only."""

import difflib
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import partial
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from unop import install, packs, plan, plugins, policy
from unop.manifest import ManifestError, authored, load, read
from unop.schema import KIND_ALIASES, PLUGIN_KINDS, plugin_pattern

from . import files
from .hooks import Refuse
from .workspace import Rejected, Workspace

SCOPES: tuple[policy.LayerName, ...] = ("workspace", "workflow")  # config.toml, and [tool.unop]
UPPER = ("operator", "parent")

type Points = Sequence[tuple[EntryPoint, Path | None]]
type Row = dict[str, Any]


def _same(pattern: Any, plugin: str) -> bool:
    try:
        return isinstance(pattern, str) and ":".join(plugin_pattern(pattern)) == plugin
    except ValueError:
        return False


def _switch(layer: policy.Layer, plugin: str) -> Row:
    """The state of the plugin in one file. fixed: the file has a rule for the whole kind, thus one switch cannot change it."""
    kind = plugin.partition(":")[0]
    denied: Any = layer.data.get("denied_plugins")
    whole = isinstance(denied, list) and any(_same(item, f"{kind}:*") for item in denied)
    return {"enabled": policy.plugin_problem([layer], plugin) is None, "fixed": f"denied_plugins has {kind}:*" if whole else None}


def _row(plugin: str, points: Points, layers: Sequence[policy.Layer], used: Iterable[str]) -> Row:
    kind, _, name = plugin.partition(":")
    rules = policy.plugin_rules(layers, plugin)
    chosen = reason = None
    try:
        point, _folder = plugins.choose(plugin, points, layers)
        chosen = point.value
    except plugins.PluginError as error:
        reason = str(error)
    return {"id": plugin, "kind": kind, "name": name, "entrypoint": chosen, "candidates": [point.value for point, _ in points],
            "overridden": plugin in policy.overrides(layers), "governed": kind in PLUGIN_KINDS, "used": plugin in used, "enabled": reason is None, "reason": reason,
            "disabled_by": rules[0][0] if rules else None, "locked_by": next((scope for scope, _ in rules if scope in UPPER), None),
            "scopes": {layer.name: _switch(layer, plugin) for layer in layers if layer.name in SCOPES}}


def _operator() -> Sequence[policy.Layer]:
    return policy.load_operator_layers(policy.operator_policy_paths())


def packages() -> list[Row]:
    """The rows of 'unop plugin list'. plugins: the state of each ID with the rules of the operator only."""
    rows: list[Row] = [*install.listing(), *install.packages()]
    try:
        found, layers = plugins.candidates(), _operator()
        return [row | {"plugins": [_row(name, found[name], layers, ()) for name in row["provides"] if name in found]} for row in rows]
    except (plugins.PluginError, policy.PolicyError):  # the row of the broken plugin has the problem
        return rows


def _refs(table: Mapping[str, Any]) -> list[str]:
    refs = table.get("packs")
    return [ref for ref in refs if isinstance(ref, str)] if isinstance(refs, list) else []


def _root(space: Workspace, shared: Path) -> Path:
    """The directory in which a pack can be: below workspace.toml, and never outside of the workspace of this server."""
    return shared.resolve() if shared.resolve().is_relative_to(space.root) else space.root


def _packs(space: Workspace, path: Path, shared: Path) -> list[str]:
    """The pack files that the workflow can name, as paths from its directory."""
    base, root = path.parent, _root(space, shared)
    found = []
    for file in space.files(".toml"):
        if file.name == "workspace.toml" or not file.resolve().is_relative_to(root):
            continue
        try:
            data = tomllib.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data.get("connections"), dict) and not data.keys() - packs.KEYS:
            found.append(file.resolve().relative_to(base, walk_up=True).as_posix())
    return found


def _webhook(data: Mapping[str, Any], name: str) -> Row | None:
    table = data.get("webhook")
    if not isinstance(table, dict):
        return None
    ref = table.get("secret_ref")  # a file that is not valid can have the secret itself here
    return {"enabled": table.get("enabled") is True, "name": str(table.get("name") or name), "secret_ref": ref if isinstance(ref, str) and re.match(r"[a-z][a-z0-9+.-]*://.", ref) else None}


def view(space: Workspace, name: object) -> Row:
    """It reads the files and imports no plugin, thus it also works for a workflow that does not load."""
    path = space.workflow(name)
    try:
        source, found, operator = read(path), plugins.candidates(), _operator()
        broken = policy.invalid(operator)
        proxy = None if broken else policy.proxy(operator)
    except (ManifestError, plugins.PluginError, policy.PolicyError) as error:
        raise Rejected(str(error)) from None
    if broken:
        raise Rejected(broken)
    layers = [*operator, policy.Layer("parent", source.parent), policy.Layer("workspace", source.config), policy.Layer("workflow", source.inline)]
    used: list[str] = []
    problem = None
    try:
        flow = load(path)
        problem = policy.invalid(authored(flow))
        used = [] if problem else plan.used(flow, layers)
    except ManifestError as error:
        problem = str(error)
    data = source.config | source.inline
    title = source.inline.get("name") or source.config.get("workflow", {}).get("name") or path.stem
    attached = [{"ref": ref, "scope": layer.name, "local": not ref.startswith(packs.KIND)} for layer in layers if layer.name != "operator" for ref in _refs(layer.data)]
    host = urlsplit(proxy.url) if proxy else None
    return {"path": name, "workflow": str(title), "problem": problem, "plugins": [_row(plugin, found[plugin], layers, used) for plugin in sorted(found)],
            "guardrails": {"packs": attached, "available_packs": _packs(space, path, source.workspace), "webhook": _webhook(data, str(title)),
                           "operator": {"proxy": f"{host.hostname}:{host.port}" if host and host.port else host.hostname if host else None,
                                        "require_strict_outputs": policy.requires_strict_outputs(operator), "isolated": any(layer.data.get("executor") for layer in operator)}}}


def _without(table: Any, key: str, keep: Callable[[Any], bool]) -> None:
    """Remove items of a list, and the list if nothing is left. The comments of the other items stay."""
    items = table.get(key, [])
    for index in reversed(range(len(items))):
        if not keep(items[index]):
            del items[index]
    if key in table and not len(items):
        del table[key]


def _add(table: Any, key: str, value: str) -> None:
    if key in table:
        table[key].append(value)
    else:
        table[key] = [value]


def _set_plugin(table: Any, plugin: str, enabled: bool) -> None:
    kind = plugin.partition(":")[0]
    if not enabled:
        if not any(_same(item, plugin) for item in table.get("denied_plugins", [])):
            _add(table, "denied_plugins", plugin)
        return
    _without(table, "denied_plugins", lambda item: not _same(item, plugin))
    if "allowed_plugins" in table and not any(_same(item, plugin) or _same(item, f"{kind}:*") for item in table["allowed_plugins"]):
        _add(table, "allowed_plugins", plugin)


def _set_pack(table: Any, ref: str, enabled: bool) -> None:
    if not enabled:
        _without(table, "packs", lambda item: item != ref)
    elif ref not in table.get("packs", []):
        _add(table, "packs", ref)


def _change(state: Row, body: Mapping[str, Any]) -> files.Change:
    """The change that the body asks for, if it is permitted."""
    scope, plugin, pack, enabled = body.get("scope"), body.get("plugin"), body.get("pack"), body.get("enabled")
    if scope not in SCOPES:
        raise Refuse(400, "scope must be workspace (config.toml) or workflow ([tool.unop]). The files of the operator and workspace.toml change only on the server")
    if not isinstance(enabled, bool):
        raise Refuse(400, "enabled must be true or false")
    if isinstance(plugin, str) == isinstance(pack, str):
        raise Refuse(400, "give plugin or pack, and not both")
    if isinstance(plugin, str):
        kind, separator, name = plugin.partition(":")
        plugin = f"{KIND_ALIASES.get(kind, kind)}{separator}{name}"
        row = next((row for row in state["plugins"] if row["id"] == plugin), None)
        if row is None:
            raise LookupError("no such plugin")
        if not row["governed"]:
            raise Refuse(400, f"{plugin} belongs to the server and not to a run, thus a workflow cannot switch it")
        if enabled and row["locked_by"]:
            raise Rejected(f"{'the operator policy' if row['locked_by'] == 'operator' else 'workspace.toml'} disables {plugin}. A workflow cannot enable it")
        if enabled and (fixed := row["scopes"][scope]["fixed"]):
            raise Rejected(f"{fixed}. Change this rule for the whole kind in the file itself")
        return partial(_set_plugin, plugin=plugin, enabled=enabled)
    here = {item["ref"] for item in state["guardrails"]["packs"] if item["scope"] == scope and item["local"]}
    if pack not in (state["guardrails"]["available_packs"] if enabled else here):
        raise LookupError("no such pack file in this workspace" if enabled else "this file does not name the pack")
    return partial(_set_pack, ref=str(pack), enabled=enabled)


def toggle(space: Workspace, body: Mapping[str, Any]) -> Row:
    """Switch one plugin, or attach one pack, in config.toml or in [tool.unop]. The file changes only if the workflow still loads."""
    with files.EDIT:
        state = view(space, body.get("path"))
        change = _change(state, body)
        path = space.workflow(body.get("path"))
        file = path if body["scope"] == "workflow" else path.with_name("config.toml")
        if file.is_symlink():
            raise Rejected(f"{file.name} is a link. Change it on the server")
        old = file.read_bytes() if file.exists() else b""
        try:
            before = load(path)
            text = old.decode().replace("\r\n", "\n") or f"[workflow]\nname = {json.dumps(state['workflow'])}\n"
            if "\r" in text or 0 < old.count(b"\r\n") < old.count(b"\n"):
                raise ValueError(f"{file.name} has two kinds of line ends")
            new = files.inline(text, change) if file == path else files.toml(text, change)
            if new == text:
                return {"changed": False, "diff": "", "problems": space.plan(body["path"])["problems"], "message": "Nothing to change"}
            known = space.plan(body["path"])["problems"] if "pack" in body else None  # a workflow can need the plugin that a person switches off
            data = (new.replace("\n", "\r\n") if b"\r\n" in old else new).encode()
            after, problems = files.check(space, before, file.name, data.decode(), read(path).workspace, known)
        except (ManifestError, policy.PolicyError, plugins.PluginError, ValueError) as error:
            raise Rejected(str(error)) from None
        if (file.read_bytes() if file.exists() else b"") != old:
            raise files.Conflict(f"{file.name} changed on disk. Try again")
        files.write(file, data)
        diff = difflib.unified_diff(old.decode().replace("\r\n", "\n").splitlines(keepends=True), new.splitlines(keepends=True), file.name, file.name)
        return {"changed": True, "diff": "".join(diff), "problems": problems,
                "message": f"Saved in {file.name}" + ("" if files.free(after) else ". This is a new version: accept it in a terminal before the next run")}
