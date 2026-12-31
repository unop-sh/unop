"""Connection packs: TOML files with [connections.*] tables that several workflows share.

A pack is data. load() of manifest.py puts its connections into the layer that names the pack, before the policy, the digests, and
the plan see that layer. Thus a pack gives no authority: each rule applies as if the author wrote the connection.
"""

import hashlib
import json
import os
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from . import plugins
from .policy import OPERATOR_ONLY

KIND = "pack:"
KEYS = {"description", "packs", "connections"}

type Tables = dict[str, dict[str, Any]]


class PackError(ValueError):
    """A pack is absent, outside of the workspace, or not valid."""


class Pack(NamedTuple):
    ref: str  # as the first file that names it writes it
    file: Path | None  # None: a plugin provides it
    digest: str  # sha256 of the file, or of the data of the plugin
    connections: Sequence[str]
    ignored: Sequence[str]  # operator-only keys, such as "api.allow_private_network"


class Alias(NamedTuple):
    name: str
    use: str
    source: str  # the file that has the alias
    changes: Sequence[str]


class _Reader:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.packs: dict[str, Pack] = {}
        self.aliases: list[Alias] = []
        self.done: dict[str, Tables] = {}

    def tables(self, refs: Any, source: str, base: Path | None, seen: tuple[str, ...] = ()) -> Tables:
        """The connections of the packs that one file names. base=None: a plugin names them."""
        if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
            raise PackError(f"{source}: packs is not a list of names")
        found: Tables = {}
        for ref in refs:
            _join(found, self._pack(ref, source, base, seen), f"{source}: two packs")
        return found

    def _pack(self, ref: str, source: str, base: Path | None, seen: tuple[str, ...]) -> Tables:
        file = None if ref.startswith(KIND) else self._file(ref, source, base)
        key = str(file or ref)
        if key in seen:
            raise PackError(f"{source}: pack {ref} makes a cycle")
        if key in self.done:
            return self.done[key]
        if file:
            raw = file.read_bytes()
            try:
                data: Any = tomllib.loads(raw.decode())
            except ValueError as error:  # also a wrong encoding
                raise PackError(f"pack {ref}: {error}") from error
        else:
            data, raw = _provided(ref, source)
        if not isinstance(data, dict) or (wrong := data.keys() - KEYS):
            raise PackError(f"pack {ref}: " + (f"{sorted(wrong)[0]} is not permitted here. A pack has only [connections.*], packs, and description" if isinstance(data, dict) else "not a table"))
        inherited = self.tables(data.get("packs", []), f"pack {ref}", file and file.parent, (*seen, key))
        own, ignored = {}, []
        for name, row in _rows(data, f"pack {ref}").items():
            ignored += [f"{name}.{item}" for item in row if OPERATOR_ONLY.fullmatch(item)]
            own[name] = {item: value for item, value in row.items() if not OPERATOR_ONLY.fullmatch(item)}
        self.done[key] = inherited | self.resolve(own, inherited, f"pack {ref}")
        self.packs[key] = Pack(ref, file, hashlib.sha256(raw).hexdigest(), list(self.done[key]), ignored)
        return self.done[key]

    def _file(self, ref: str, source: str, base: Path | None) -> Path:
        if base is None:
            raise PackError(f"{source}: a pack of a plugin can name only packs of plugins, not {ref}")
        file = (base / ref).resolve()  # it follows links, thus a link cannot leave the root
        if not file.is_relative_to(self.root) or file.suffix != ".toml":
            raise PackError(f"{source}: pack {ref} must be a .toml file below {self.root}")
        if not file.is_file():
            raise PackError(f"{source}: there is no pack {ref}. A path starts at the file that names it. A pack of a plugin is pack:NAME")
        if sys.platform != "win32" and file.stat().st_uid != os.getuid():  # as for workspace.toml
            raise PackError(f"{file} has a different owner")
        return file

    def resolve(self, table: Tables, inherited: Tables, source: str) -> Tables:
        """Replace each use = "NAME" with the connection NAME of a pack, and the keys that the table changes."""
        found: Tables = {}
        for name, row in table.items():
            if "use" not in row:
                if name in inherited:
                    raise PackError(f'{source}: a pack also has connection {name}. Write use = "{name}" in the table to change some of its keys, or select a different name')
                found[name] = row
                continue
            if not isinstance(row["use"], str) or row["use"] not in inherited:
                raise PackError(f"{source}: connection {name}: no pack has connection {row['use']}. The packs have: {', '.join(sorted(inherited)) or 'nothing. Name a pack in packs = [...]'}")
            old, new = inherited[row["use"]], {key: value for key, value in row.items() if key != "use"}
            found[name] = old | {key: _over(old[key], value) if isinstance(value, dict) and isinstance(old.get(key), dict) else value for key, value in new.items()}
            self.aliases.append(Alias(name, row["use"], source, list(new)))
        return found


def _over(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Merge headers or gates. The names of headers have no upper and lower case."""
    names = {str(key).lower() for key in new}
    return {key: value for key, value in old.items() if str(key).lower() not in names} | dict(new)


def _rows(data: Mapping[str, Any], source: str) -> Tables:
    table = data.get("connections", {})
    if not isinstance(table, dict) or not all(isinstance(row, dict) for row in table.values()):
        raise PackError(f"{source}: connections is not a table of tables")
    return table


def _join(found: Tables, more: Tables, what: str) -> None:
    for name, row in more.items():
        if found.setdefault(name, row) != row:
            raise PackError(f"{what} have a different connection {name}")


def _provided(ref: str, source: str) -> tuple[Any, bytes]:
    try:
        data = plugins.load(ref)()
    except plugins.PluginError as error:
        raise PackError(f"{source}: {error}") from error
    try:
        return data, json.dumps(data, sort_keys=True, allow_nan=False).encode()
    except (TypeError, ValueError) as error:
        raise PackError(f"pack {ref}: {error}") from error


def expand(layers: Sequence[tuple[str, Path, Mapping[str, Any]]], root: Path) -> tuple[list[dict[str, Any]], list[Pack], list[Alias]]:
    """layers: (file name, its directory, its table), the widest first. Return the tables with the connections of their packs.

    A pack of a wide file is also in the narrower files. A table without connections stays without: it restricts nothing.
    An alias for a connection of a wide file keeps the limits of that file. Only its headers can be different.
    """
    reader = _Reader(root)
    inherited: Tables = {}
    out: list[dict[str, Any]] = []
    for source, base, data in layers:
        own = reader.tables(data.get("packs", []), source, base)
        _join(inherited, own, f"{source}: two packs")
        written = data.get("connections")
        uses = isinstance(written, dict) and any(isinstance(row, dict) and "use" in row for row in written.values())
        if not own and not uses and not (inherited and "connections" in data):
            out.append(dict(data))
            continue
        table = _rows(data, source)
        found = reader.resolve(table, inherited, source)
        aliases = {name: row["use"] for name, row in table.items() if "use" in row}
        for wide in out:
            if limits := wide.get("connections"):
                wide["connections"] = limits | {name: limits[use] | {key: found[name][key] for key in ("headers",) if key in found[name]}
                                                for name, use in aliases.items() if use in limits}
        out.append(dict(data) | {"connections": inherited | found})
        inherited |= {name: found[name] for name in aliases}
    return out, list(reader.packs.values()), reader.aliases
