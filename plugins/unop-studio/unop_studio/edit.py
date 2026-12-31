"""Change one setting in a file of a workflow. The text around it stays as it is. 'unop check' must accept the new text before the file changes."""

import ast
import copy
import difflib
import math
import re
from collections.abc import Mapping
from functools import partial
from typing import Any

import tomlkit
from tomlkit.items import AoT
from unop.manifest import Manifest, ManifestError, load
from unop.schema import Connection
from unop_daemon.files import Conflict as Conflict, check, inline, toml, write
from unop_daemon.workspace import Workspace

from .graph import SIDECARS, STEP_DEFAULTS, functions, literal, step_call, versions


# Python.


def step(source: str, name: str, values: Mapping[str, Any]) -> str:
    """Change the arguments of @wf.step(name). All other bytes stay."""
    for key, value in values.items():
        number = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf
        if key not in STEP_DEFAULTS or not (key == "retries" and number and isinstance(value, int) or key == "backoff_s" and number or key == "scope" and value in ("run", "workflow")
                                            or key == "key" and (value is None or isinstance(value, str) and value)):
            raise ValueError(f"{key} = {value!r} is not possible for a step")
    for key, value in values.items():
        source = _argument(source, name, key, value)
    return source


def _find(tree: ast.AST, name: str) -> ast.Call:
    found = [call for function in functions(tree) if (call := step_call(function)) and literal(call.args[0]) == name]
    if len(found) != 1:
        raise ValueError(f"the file has {len(found)} steps with the name {name}")
    return found[0]


def _argument(source: str, name: str, key: str, value: Any) -> str:
    tree = ast.parse(source)
    call = _find(tree, name)
    lines = source.encode().splitlines(keepends=True)

    def place(line: int | None, column: int | None) -> int:
        assert line is not None and column is not None
        return sum(map(len, lines[:line - 1])) + column

    data, default = b"".join(lines), STEP_DEFAULTS[key]
    items: list[Any] = [*call.args, *call.keywords]
    index = next((number for number, item in enumerate(items) if isinstance(item, ast.keyword) and item.arg == key), None)
    if index is None:
        if value == default:
            return source
        at = place(items[-1].end_lineno, items[-1].end_col_offset)
        data = data[:at] + f", {key}={value!r}".encode() + data[at:]
    else:
        item = items[index].value
        if literal(item) is ...:
            raise ValueError(f"the code computes {key}. Change it in the file")
        if type(literal(item)) is type(value) and literal(item) == value:
            return source
        start, end = place(item.lineno, item.col_offset), place(item.end_lineno, item.end_col_offset)
        before = place(items[index - 1].end_lineno, items[index - 1].end_col_offset)
        if value == default and b"#" not in data[before:start]:
            data = data[:before] + data[end:]
        else:
            data = data[:start] + repr(value).encode() + data[end:]
    text = data.decode()
    try:
        trees = tree, ast.parse(text)
    except SyntaxError:  # for example, brackets around a value
        raise ValueError(f"this form cannot change {key} safely. Change it in the file") from None
    for item in trees:
        _find(item, name).keywords.clear()
    if ast.dump(trees[0]) != ast.dump(trees[1]):
        raise ValueError(f"this form cannot change {key} safely. Change it in the file")
    return text


# TOML.


def _merge(table: Any, new: Mapping[str, Any]) -> None:
    """Set only the values that are different, so that the comments and the form of the others stay."""
    old = table.unwrap() if hasattr(table, "unwrap") else dict(table)
    for key in old.keys() - new.keys():
        del table[key]
    for key, value in new.items():
        if key in old and isinstance(old[key], dict) and isinstance(value, dict):
            _merge(table[key], value)
        elif key not in old or type(old[key]) is not type(value) or old[key] != value:
            table[key] = value


def _set(tables: Any, change: Mapping[str, Any]) -> None:
    """Do the change in a TOML document or in a plain dictionary: the two results are compared."""
    kind, value, plain = change["kind"], change.get("value"), type(tables) is dict
    if kind in ("vars", "connections"):
        name = change["name"]
        if value is None:
            del tables[kind][name]
            if not len(tables[kind]):
                del tables[kind]
            return
        if kind not in tables:
            tables[kind] = {} if plain else tomlkit.table(is_super_table=kind == "connections")
        if plain or name not in tables[kind] or not isinstance(value, dict) or not isinstance(tables[kind][name], dict):
            tables[kind][name] = copy.deepcopy(value)
        else:
            _merge(tables[kind][name], value)
        return
    index = change.get("index")
    if value is None:
        del tables[kind][index]
        if not len(tables[kind]):
            del tables[kind]
    elif index is not None:
        if plain:
            tables[kind][index] = copy.deepcopy(value)
        else:
            _merge(tables[kind][index], value)
    elif kind in tables:
        tables[kind].append(copy.deepcopy(value) if plain or not isinstance(tables[kind], AoT) else tomlkit.item(value))
    else:
        tables[kind] = [copy.deepcopy(value)] if plain else tomlkit.aot()
        if not plain:
            tables[kind].append(tomlkit.item(value))


# Files.


def _source(manifest: Manifest, change: Mapping[str, Any]) -> str:
    """The file that has the setting, or the file for a new one."""
    kind, own = change["kind"], manifest.workflow_path.name
    if kind == "step":
        return own
    if kind in ("routes", "hooks"):
        source = change.get("source") if change.get("index") is not None else f"{kind}.toml"
        if source not in (own, "config.toml", f"{kind}.toml"):
            raise ValueError(f"the studio does not change {source}")
        return str(source)
    for source, layer in ((own, manifest.inline), ("config.toml", manifest.config)):
        table = layer.get(kind)
        if isinstance(table, dict) and change["name"] in table:
            return source
    return "config.toml" if manifest.config else own


def _valid(change: Mapping[str, Any]) -> None:
    kind, value = change.get("kind"), change.get("value")
    if kind == "step":
        if not isinstance(change.get("name"), str) or not isinstance(value, dict):
            raise ValueError("a change of a step needs name and value")
    elif kind in ("vars", "connections"):
        if not isinstance(name := change.get("name"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError("write a name with letters, digits, - and _ only")
        if kind == "connections" and value is not None:
            Connection.model_validate(value)
            if (secret := value.get("secret_ref")) and not re.match(r"[a-z][a-z0-9+.-]*://.", secret):
                raise ValueError("secret_ref is a reference, such as env://API_TOKEN. Never write a secret in a file")
    elif kind in ("routes", "hooks"):
        index = change.get("index")
        if index is not None and (not isinstance(index, int) or isinstance(index, bool) or index < 0) or value is None and index is None or not isinstance(value, dict | None):
            raise ValueError(f"a change of {kind} needs index or value")
    else:
        raise ValueError("kind must be step, vars, connections, routes, or hooks")


def _moved(text: str, old: str, new: str) -> str:
    """The fixtures with the new address in their keys. If not, a dry run finds no fixture after a change of base_url."""
    return re.sub(rf'("[A-Z*]+ ){re.escape(old)}(?=(?:[/?][^"\\]*)?"\s*:)', lambda found: found[1] + new, text)


def apply(workspace: Workspace, name: object, seen: Mapping[str, Any], change: Mapping[str, Any]) -> str:
    """Do one change. seen has the digests of the files that the person looked at. Return the difference as text."""
    path = workspace.workflow(name)
    _valid(change)
    try:
        manifest = load(path)
    except ManifestError as error:
        raise Conflict(str(error)) from None
    target = _source(manifest, change)
    file = path.with_name(target)
    if target not in (path.name, *SIDECARS) or file.is_symlink():
        raise ValueError(f"the studio does not change {target}")
    if versions(path)[target] != seen.get(target):
        raise Conflict(f"{target} changed on disk. Load the graph again")
    old = file.read_bytes().decode() if file.exists() else ""
    ends = old.count("\r\n")
    if ends and ends != old.count("\n"):
        raise ValueError(f"{target} has two kinds of line ends")
    text = old.replace("\r\n", "\n")
    if change["kind"] == "step":
        new = step(text, change["name"], change["value"])
    else:
        new = inline(text, partial(_set, change=change)) if target == path.name else toml(text, partial(_set, change=change))
    if new == text:
        return ""
    data = new.replace("\n", "\r\n") if ends else new
    check(workspace, manifest, target, data)
    if versions(path)[target] != seen.get(target):
        raise Conflict(f"{target} changed on disk. Load the graph again")
    changes = [(target, text, new)]
    writes = [(file, data.encode())]
    if change["kind"] == "connections" and isinstance(change["value"], dict) and (address := change["value"].get("base_url")):
        known: Any = manifest.data.get("connections", {})
        before = known.get(change["name"], {}).get("base_url")
        answers = path.with_name("fixtures.json")
        if before and answers.is_file() and not answers.is_symlink():
            was = answers.read_bytes().decode()
            if (now := _moved(was, before.rstrip("/"), address.rstrip("/"))) != was:
                writes.append((answers, now.encode()))
                changes.append((answers.name, was, now))
    for place, content in writes:  # last: a fixtures.json that nobody can read must not be an error after the change
        write(place, content)
    return "".join(line for name, was, now in changes for line in difflib.unified_diff(was.splitlines(keepends=True), now.splitlines(keepends=True), name, name))
