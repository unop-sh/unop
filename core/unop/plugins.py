"""Plugin discovery: the unop.plugins entry-point group and ~/.config/unop/plugins/*/plugin.toml.

A plugin.toml has [plugin] with provides = ["runner:example"] and entrypoint = "plugin:Class". Discovery is
outside the workspace on purpose. A workspace plugin would run code that the user did not accept.
"""

import contextlib
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import Any

from . import policy
from .contracts import ConnectionDriver, Request, Response, Risk
from .defaults.http import HttpDriver
from .schema import PLUGIN_KINDS

GROUP = "unop.plugins"
_RULES: ContextVar[tuple[policy.Layer, ...]] = ContextVar("rules", default=())  # of the plugin that starts now


class PluginError(Exception):
    """A plugin is absent, or two plugins provide the same ID."""


def _local() -> list[tuple[EntryPoint, Path]]:
    found: list[tuple[EntryPoint, Path]] = []
    for file in sorted((Path.home() / ".config/unop/plugins").glob("*/plugin.toml")):
        try:
            plugin = tomllib.loads(file.read_text(encoding="utf-8"))["plugin"]
            found += [(EntryPoint(name, plugin["entrypoint"], GROUP), file.parent) for name in plugin["provides"]]
        except (KeyError, ValueError) as error:
            raise PluginError(f"{file}: {error!r}") from error
    return found


def candidates() -> Mapping[str, list[tuple[EntryPoint, Path | None]]]:
    """Each entry point that provides an ID, with the directory of a local plugin. This imports nothing."""
    found: dict[str, list[tuple[EntryPoint, Path | None]]] = {}
    for point in entry_points(group=GROUP):
        if all(point.value != other.value for other, _ in found.setdefault(point.name, [])):
            found[point.name].append((point, None))
    for point, folder in _local():
        # The same text in two local directories is two different plugins. The same text as a package is that package.
        if all(point.value != other.value or place for other, place in found.setdefault(point.name, [])):
            found[point.name].append((point, folder))
    return found


def discover() -> Mapping[str, EntryPoint]:
    """Map each provides ID, such as runner:example, to its entry point. Do not import the plugin. load() refuses an ID of two plugins."""
    return {name: points[0][0] for name, points in candidates().items()}


def _operator(layers: Iterable[policy.Layer]) -> list[policy.Layer]:
    """The layers, with the operator files if none of them is here: no caller can forget the rules of the operator."""
    known = list(layers)
    return known if any(layer.name == "operator" for layer in known) else [*policy.load_operator_layers(policy.operator_policy_paths()), *known]


def find(name: str, layers: Iterable[policy.Layer] = ()) -> tuple[EntryPoint, Path | None]:
    """The one entry point that can load for this ID. Import nothing. Each error of load() comes from here, thus before the import."""
    points = candidates().get(name, [])
    if name.partition(":")[0] in PLUGIN_KINDS or len(points) > 1:  # a server starts its own plugins also without a valid policy
        try:
            layers = _operator(layers)
        except policy.PolicyError as error:
            raise PluginError(str(error)) from error
    return choose(name, points, list(layers))


def choose(name: str, points: Sequence[tuple[EntryPoint, Path | None]], rules: Sequence[policy.Layer]) -> tuple[EntryPoint, Path | None]:
    """find() for known candidates and complete layers."""
    try:
        if problem := policy.plugin_problem(rules, name):
            raise PluginError(problem)
        wanted = policy.overrides(rules).get(name)
    except policy.PolicyError as error:
        raise PluginError(str(error)) from error
    if not points:
        raise PluginError(f"no installed plugin provides {name}")
    values = [point.value for point, _ in points]
    if wanted and wanted not in values:
        raise PluginError(f"operator policy: plugin_overrides names {wanted} for {name}, but no installed plugin provides that. Installed: {', '.join(values)}")
    chosen = [item for item in points if item[0].value == wanted] if wanted else points
    if len(chosen) > 1:
        raise PluginError(f"two plugins provide {name}: {' and '.join(values)}. Remove one of them" + (
            f", or the operator names one of them in [plugin_overrides] of {policy.operator_policy_paths()[0]}" if len(set(values)) > 1 else ", or change the name of its module"))
    return chosen[0]


def problem(name: str, layers: Iterable[policy.Layer]) -> str | None:
    """Why this installed plugin cannot load, without an import. None also if no plugin provides the ID and no rule excludes it."""
    try:
        find(name, layers)
    except PluginError as error:
        return None if str(error) == f"no installed plugin provides {name}" else str(error)
    return None


@contextlib.contextmanager
def limited(rules: Iterable[policy.Layer]) -> Iterator[None]:
    """load() also applies these rules in this block."""
    token = _RULES.set((*_RULES.get(), *rules))
    try:
        yield
    finally:
        _RULES.reset(token)


def load(name: str) -> Any:
    """Import the plugin and return the object that it provides. A plugin that loads a different plugin has the rules of its own start."""
    point, folder = find(name, _RULES.get())
    if folder and str(folder) not in sys.path:
        sys.path.append(str(folder))
    return point.load()


def start(kind: str, name: str, layers: Sequence[policy.Layer], rules: Sequence[policy.Layer] = ()) -> Any:
    """Construct a plugin with its [plugins.<name>] table. rules: more layers that can exclude it, but that give it no settings."""
    with limited([*layers, *rules]):
        provided = load(f"{kind}:{name}")
        try:
            return provided(**policy.plugin_table(layers, name))
        except Exception as error:  # for example, a setting is not valid
            raise PluginError(f"{kind} {name} did not start: {error}") from error


def connection_driver(type: str, layers: Sequence[policy.Layer], connection: str) -> ConnectionDriver:
    if type == "http":
        return HttpDriver(allow_private_network=policy.allows(layers, connection, "allow_private_network"),
                          allow_insecure_http=policy.allows(layers, connection, "allow_insecure_http"),
                          secret_header=policy.http_setting(layers, connection, "secret_header"),
                          expect_content_type=policy.http_setting(layers, connection, "expect_content_type"),
                          headers=policy.http_headers(layers, connection), proxy=policy.proxy(layers))
    driver: ConnectionDriver = start("connection", type, layers)
    if isinstance(driver, HttpDriver):  # a plugin that uses the HTTP driver of core
        driver.proxy = policy.proxy(layers)
    return driver


class Absent:
    """A connection type without an installed plugin. The plan and the dry run use it: they send nothing."""

    idempotent = False

    def __init__(self, type: str) -> None:
        self.type = type

    def canonicalize(self, raw: Request) -> Request:
        return raw._replace(op=raw.op.upper())

    def classify(self, req: Request) -> Risk:
        return "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        raise PluginError(f"no installed plugin provides connection:{self.type}")


def planned_driver(type: str, layers: Sequence[policy.Layer], connection: str) -> ConnectionDriver:
    """As connection_driver, but a type without a plugin that can load gives Absent. problem() has the reason."""
    absent = type != "http" and (f"connection:{type}" not in discover() or problem(f"connection:{type}", layers))
    return Absent(type) if absent else connection_driver(type, layers, connection)


def risk(driver: ConnectionDriver, request: Request, changes: bool) -> Risk:
    """changes: the code gives undo or irreversible. Without the plugin, only this shows that the request changes something."""
    return ("mutate" if changes else "read") if isinstance(driver, Absent) else driver.classify(request)
