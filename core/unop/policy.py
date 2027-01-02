"""Authority lattice and TOFU store. Each layer can only restrict. Gates take the maximum, budgets the minimum."""

import contextlib
import difflib
import ipaddress
import json
import os
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import SplitResult, unquote, urlsplit

from pydantic import ValidationError

from . import system
from .contracts import Json, Request, Risk
from .schema import PLUGIN_KINDS, Config, Connection, Gate, OperatorConnection, Policy, Retention, plugin_pattern

type LayerName = Literal["operator", "parent", "workspace", "workflow", "step", "agent_call"]

ORDER: tuple[Gate, ...] = ("allow", "ask", "deny")
DEFAULT_GATE: Mapping[Risk, Gate] = {"read": "allow", "mutate": "ask"}
LIMITS = {"approval_ttl_s": 24 * 3600, "request_timeout_s": 30, "max_hook_depth": 2}
OPERATOR_ONLY = re.compile(r"allow_insecure_.*|allow_private_network|tls|proxy_url|proxy_auth_ref|no_proxy")  # these keys of a plugin table count only in an operator file
PORTS = {"http": 80, "https": 443}


class Layer(NamedTuple):
    """One policy layer: parsed TOML after template resolution.

    Core blocks: connections.<name> = {base_url, methods, paths, secret_ref, headers, gates}, tools, budget.
    Operator-only connection keys: allow_private_network, allow_insecure_http. Operator-only top-level keys: require_strict_outputs, proxy_url, proxy_auth_ref, no_proxy, plugin_overrides.
    Namespaces custom.* and plugins.* pass through. An absent block does not restrict.
    """

    name: LayerName
    data: Mapping[str, Json]


class Decision(NamedTuple):
    gate: Gate
    reason: str


class Acceptance(NamedTuple):
    workflow_path: Path
    manifest_digest: str
    code_digest: str
    isolated: bool = False  # accepted for isolated runs only


class Proxy(NamedTuple):
    """An HTTP CONNECT proxy. Only an operator file can set it."""

    url: str
    auth_ref: str | None
    direct: tuple[str, ...]

    def covers(self, host: str) -> bool:
        """False for this computer and for a target of no_proxy."""
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            name = host.lower().rstrip(".")
            return name != "localhost" and not any(name == item.lower() or item.startswith(".") and name.endswith(item.lower()) for item in self.direct)
        networks = [ipaddress.ip_network(item) for item in self.direct if re.search(r"[/:]|^[\d.]+$", item)]
        return not address.is_loopback and not any(address in network for network in networks)


class PolicyError(Exception):
    """An operator policy file is not valid TOML."""


def operator_policy_paths() -> Sequence[Path]:
    """Return ~/.config/unop/policy.toml, and /etc/unop/policy.toml or its place on Windows."""
    return [Path.home() / ".config/unop/policy.toml", system.policy_file()]


def load_operator_layers(paths: Sequence[Path]) -> Sequence[Layer]:
    """Return one operator layer for each file that exists. An unreadable file is an error, not an absent file."""
    layers = []
    for path in paths:
        try:
            layers.append(Layer("operator", tomllib.loads(path.read_text(encoding="utf-8"))))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            raise PolicyError(f"{path}: {error}") from error
    return layers


def _parse(layer: Layer) -> Policy | Config:
    return (Policy if layer.name == "operator" else Config).model_validate(dict(layer.data))


def invalid(layers: Sequence[Layer]) -> str | None:
    """Return the first unknown key or wrong value in the layers."""
    for layer in layers:
        try:
            _parse(layer)
        except ValidationError as error:
            return _explained(layer, error)
    if len(_proxies(layers)) > 1:
        return "operator policy: the operator files have different values for proxy_url, proxy_auth_ref, or no_proxy"
    try:
        overrides(layers)
    except PolicyError as error:
        return str(error)
    return None


def _explained(layer: Layer, error: ValidationError) -> str:
    """The file, the place, and the wrong word. An unknown key comes first: it is often the reason for an absent one."""
    found = error.errors()
    first = next((item for item in found if item["type"] == "extra_forbidden"), found[0])
    *place, key = first["loc"] or ("",)
    file = {"parent": "workspace.toml", "workspace": "config.toml", "workflow": "[tool.unop]"}.get(layer.name, f"{layer.name} policy")
    if first["type"] != "extra_forbidden":
        return f"{file}: {'.'.join(map(str, first['loc']))}: {first['msg']}"
    if layer.name != "operator" and not place and key in Policy.model_fields:
        return f"{file}: only the operator policy can have '{key}'"
    absent = [str(item["loc"][-1]) for item in found if item["type"] == "missing" and list(item["loc"][:-1]) == place]
    model = (Policy if layer.name == "operator" else Config).model_json_schema()
    known = [name for table in (model, *model.get("$defs", {}).values()) for name in table.get("properties", {})]
    near = difflib.get_close_matches(str(key), absent, 1) or difflib.get_close_matches(str(key), known, 1)
    return ": ".join([file, *([".".join(map(str, place))] if place else []), f"'{key}' is not a key"]) + (f". Did you mean '{near[0]}'?" if near else "")


def _proxies(layers: Iterable[Layer]) -> set[Proxy]:
    found: set[Proxy] = set()
    for layer in layers:
        table: Any = layer.data
        if layer.name == "operator" and table.get("proxy_url"):
            found.add(Proxy(table["proxy_url"].rstrip("/"), table.get("proxy_auth_ref"), tuple(table.get("no_proxy") or ())))
    return found


def proxy(layers: Sequence[Layer]) -> Proxy | None:
    """The proxy of the operator files. A layer of the author cannot set one, and the environment has no effect."""
    if problem := invalid(layers):
        raise PolicyError(problem)
    return next(iter(_proxies(layers)), None)


def origin(url: str | SplitResult) -> tuple[str, str, int]:
    """Return (scheme, host, port). Raise ValueError if the URL is not a plain HTTP URL."""
    parts = urlsplit(url) if isinstance(url, str) else url
    if re.search(r"https?:$", parts.netloc):  # base_url + "https://host/...": a model often gives a full address
        raise ValueError("give only a path that starts with /, not a full address. The connection has the server")
    if parts.scheme not in PORTS or not parts.hostname or "@" in parts.netloc or parts.fragment:
        raise ValueError("not a plain HTTP URL")
    return parts.scheme, parts.hostname, parts.port or PORTS[parts.scheme]


def _path(raw: str) -> str:
    """Decode a URL path. Reject each form that a server can resolve to a different path."""
    path = unquote(raw or "/")
    if re.search(r"%2[ef5]|\\|[\x00-\x1f\x7f]", path, re.I) or re.search(r"%2f|%5c", raw, re.I):
        raise ValueError("ambiguous path")
    if any(segment.partition(";")[0] in (".", "..") for segment in path.split("/")):  # some servers remove ";name=value" and then read ".."
        raise ValueError("relative path segment")
    return path


def split(url: str) -> tuple[str, str]:
    """Split scheme://authority/operand of a connection type other than http. shortcut: no IPv6 literals."""
    match = re.fullmatch(r"([a-z][a-z0-9+.-]*://(?:\w[\w.-]*@)?\w[\w.-]*(?::\d+)?)(?:/([^\x00-\x1f\x7f]*))?", url, re.A)
    if match is None:
        raise ValueError("not a plain scheme://authority/operand")
    if any(segment in (".", "..") for segment in (match[2] or "").split("/")):
        raise ValueError("relative path segment")
    return match[1], match[2] or ""


def target(connection: Mapping[str, Any], operand: str) -> str:
    base: str = connection["base_url"].rstrip("/")
    return base + operand if connection.get("type", "http") == "http" else f"{base}/{operand}"


def _refusal(connection: Connection, request: Request) -> str | None:
    """Return the reason why this layer refuses the request."""
    try:
        if connection.type == "http":
            parts = urlsplit(request.target)
            permitted, path = origin(parts) == origin(connection.base_url), _path(parts.path)
        else:
            base, path = split(request.target)
            own = split(connection.base_url.rstrip("/"))
            if own[1]:
                return f"connection {request.connection}: base_url must have no path: {own[0]}. Put {own[1]} into paths and into the request"
            permitted = own[0] == base
        if not permitted:
            return f"connection {request.connection}: origin is not permitted"
    except ValueError as error:
        return str(error)
    if request.op not in connection.methods:
        return f"method {request.op} is not permitted"
    if not any(re.fullmatch(re.escape(p).replace(r"\*", ".*"), path, re.S) for p in connection.paths):
        return f"path {path} is not permitted"
    if request.secret_ref is not None and request.secret_ref != connection.secret_ref:
        return f"secret {request.secret_ref} is not bound to this origin"
    return None


def decide(layers: Sequence[Layer], request: Request, risk: Risk) -> Decision:
    """Deny unless each layer permits the request. The gate is the maximum of all layers."""
    if problem := invalid(layers):
        return Decision("deny", problem)
    gate: Gate = "allow"
    ruled = False
    types, headers, answers = set(), set(), set()
    fixed: dict[str, str] = {}
    asked: set[str] = set()
    given: list[set[str]] = []
    for layer in layers:
        if "connections" not in layer.data:
            continue
        connection = _parse(layer).connections.get(request.connection)
        if connection is None:
            return Decision("deny", f"{layer.name} policy: no connection {request.connection}")
        types.add(connection.type)
        if len(types) > 1:  # a plugin must not send with a rule that the operator wrote for a different driver
            return Decision("deny", f"{layer.name} policy: connection {request.connection} has a different type")
        headers.add((connection.secret_header or "Authorization").lower())
        if len(headers) > 1:
            return Decision("deny", f"{layer.name} policy: connection {request.connection} has a different secret_header")
        if connection.expect_content_type:
            answers.add(connection.expect_content_type.lower())
        if len(answers) > 1:
            return Decision("deny", f"{layer.name} policy: connection {request.connection} has a different expect_content_type")
        names = {name.lower() for name in connection.headers}
        if any(fixed.setdefault(name.lower(), value) != value for name, value in connection.headers.items()):
            return Decision("deny", f"{layer.name} policy: connection {request.connection} has a different value in headers")
        if layer.name == "operator":
            given.append(names)
        else:
            asked |= names
        if reason := _refusal(connection, request):
            return Decision("deny", f"{layer.name} policy: {reason}")
        default: Gate = "allow"
        if layer.name == "operator":
            ruled, default = True, DEFAULT_GATE[risk]
        gate = max(gate, connection.gates.get(request.op, default), key=ORDER.index)
    if not ruled:
        return Decision("deny", "no operator rule permits this request")
    if extra := sorted(asked - set.intersection(*given)):
        return Decision("deny", f"operator policy: connection {request.connection}: header {extra[0]} is not permitted. Only the operator can add it to headers of the rule")
    return Decision(gate, "all layers permit this request")


def decide_tool(layers: Sequence[Layer], tool: str, risk: Risk) -> Decision:
    """Deny unless each layer lists the tool. A mutating tool always asks."""
    if problem := invalid(layers):
        return Decision("deny", problem)
    listing = [layer for layer in layers if "tools" in layer.data]
    if not any(layer.name == "operator" for layer in listing):
        return Decision("deny", f"no operator rule permits tool {tool}")
    for layer in listing:
        if tool not in _parse(layer).tools:
            return Decision("deny", f"{layer.name} policy: tool {tool} is not permitted")
    return Decision(DEFAULT_GATE[risk], "all layers permit this tool")


def allows(layers: Sequence[Layer], connection: str, key: Literal["allow_private_network", "allow_insecure_http"]) -> bool:
    """Each operator layer with a rule for the connection must permit it."""
    rules = [_parse(layer).connections.get(connection) for layer in layers
             if layer.name == "operator" and "connections" in layer.data]
    return bool(rules) and all(isinstance(r, OperatorConnection) and getattr(r, key) for r in rules)


def http_setting(layers: Sequence[Layer], connection: str, key: Literal["secret_header", "expect_content_type"]) -> str | None:
    """The layers of a permitted request agree. See decide()."""
    rules = [_parse(layer).connections.get(connection) for layer in layers if "connections" in layer.data]
    return next((value for rule in rules if rule and (value := getattr(rule, key))), None)


def http_headers(layers: Sequence[Layer], connection: str) -> Mapping[str, str]:
    """The fixed headers of all layers. The layers of a permitted request agree. See decide()."""
    rules = [_parse(layer).connections.get(connection) for layer in layers if "connections" in layer.data]
    return {name: value for rule in rules if rule for name, value in rule.headers.items()}


def requires_strict_outputs(layers: Sequence[Layer]) -> bool:
    return any(layer.name == "operator" and layer.data.get("require_strict_outputs") for layer in layers)


def effective_budget(layers: Sequence[Layer]) -> Mapping[str, int]:
    budget: dict[str, int] = {}
    for layer in layers:
        for key, value in _parse(layer).budget.model_dump(exclude_none=True).items():
            budget[key] = min(value, budget.get(key, value))
    return budget


def limits(layers: Sequence[Layer]) -> Mapping[str, int]:
    """The smallest value of the operator files, or the default. A layer of the author can only make it smaller."""
    found = dict(LIMITS)
    for operator in (True, False):
        for key in found:
            values = [value for layer in layers if (layer.name == "operator") is operator
                      and (value := getattr(_parse(layer).limits, key)) is not None]
            if values:
                found[key] = min(values) if operator else min(found[key], *values)
    return found


def covered(operator: Sequence[Layer], data: Mapping[str, Any]) -> bool:
    """True if the operator policy has a rule for each connection, tool, and plugin table of the manifest."""
    ruled = {key: {name for layer in operator for name in layer.data.get(key) or ()}  # type: ignore[union-attr]
             for key in ("connections", "tools", "plugins")}
    declared = [(key, name) for key in ruled for name in data.get(key) or ()]
    return any(key != "plugins" for key, _ in declared) and all(name in ruled[key] for key, name in declared)


def operator_files(layers: Sequence[Layer]) -> list[Layer]:
    """The layers that the operator wrote. The last operator layer is the accepted manifest: the author wrote it."""
    return [layer for layer in layers if layer.name == "operator"][:-1]


def flow_layers(layers: Sequence[Layer], data: Mapping[str, Any], authored: Sequence[Layer]) -> list[Layer]:
    """Layers of a subflow: the operator, its own accepted rules, the restrictions of the parent, and its own files."""
    operator = operator_files(layers)
    return [*operator, accepted_layer(operator, data), *(layer for layer in layers if layer.name != "operator"), *authored]


def accepted_layer(operator: Sequence[Layer], data: Mapping[str, Any]) -> Layer:
    """The operator layer that acceptance of a manifest creates. It fills only the blocks that no operator file has.

    The gates of the manifest are not included. An author cannot lower a gate.
    """
    rules: dict[str, Json] = {}
    if not any("connections" in layer.data for layer in operator):
        rules["connections"] = {name: {key: value for key, value in connection.items() if key != "gates"}
                                for name, connection in (data.get("connections") or {}).items()}
    if not any("tools" in layer.data for layer in operator):
        rules["tools"] = list(data.get("tools") or [])
    ruled = {name for layer in operator for name in layer.data.get("plugins") or ()}  # type: ignore[union-attr]
    rules["plugins"] = {name: {key: value for key, value in table.items() if not OPERATOR_ONLY.fullmatch(key)} for name, table in (data.get("plugins") or {}).items() if name not in ruled}
    return Layer("operator", rules)


def plugin_table(layers: Sequence[Layer], name: str) -> Mapping[str, Any]:
    """Return [plugins.<name>] of the last operator layer that has it. An author table counts only after acceptance."""
    tables: list[Any] = [layer.data.get("plugins") or {} for layer in layers if layer.name == "operator"]
    return next((table[name] for table in reversed(tables) if name in table), {})


def _plugin_rule(layer: Layer, plugin_id: str) -> str | None:
    """Why this one layer excludes the plugin."""
    keys = layer.data.keys() & {"allowed_plugins", "denied_plugins"}
    if not keys:
        return None
    try:
        rules = _parse(layer._replace(data={key: layer.data[key] for key in keys}))  # invalid() reports the other keys
    except ValidationError as error:  # no rule that nobody can read permits something
        return _explained(layer, error)
    kind, _, name = plugin_id.partition(":")

    def matches(patterns: Iterable[str]) -> bool:
        return any(kind == own and wanted in ("*", name) for own, wanted in map(plugin_pattern, patterns))

    if matches(rules.denied_plugins):
        return f"{layer.name} policy: plugin {plugin_id} is disabled by denied_plugins"
    if rules.allowed_plugins is not None and not matches(rules.allowed_plugins):
        return f"{layer.name} policy: plugin {plugin_id} is disabled, because it is not in allowed_plugins"
    return None


def plugin_rules(layers: Iterable[Layer], plugin_id: str) -> list[tuple[LayerName, str]]:
    """Each layer that excludes the plugin, with its reason, widest first. A different layer cannot permit the plugin again."""
    if plugin_id.partition(":")[0] not in PLUGIN_KINDS:  # only a server loads it
        return []
    return [(layer.name, reason) for layer in layers if (reason := _plugin_rule(layer, plugin_id))]


def plugin_problem(layers: Iterable[Layer], plugin_id: str) -> str | None:
    """Why the plugin cannot load, or None."""
    return next((reason for _, reason in plugin_rules(layers, plugin_id)), None)


def overrides(layers: Iterable[Layer]) -> Mapping[str, str]:
    """[plugin_overrides] of the operator files: the entry point that wins if two plugins provide one ID."""
    found: dict[str, str] = {}
    for layer in layers:
        table: Any = layer.data.get("plugin_overrides") if layer.name == "operator" else None
        if table is None:
            continue
        try:
            rules = _parse(layer._replace(data={"plugin_overrides": table}))
        except ValidationError as error:
            raise PolicyError(_explained(layer, error)) from error
        for name, entry in rules.plugin_overrides.items() if isinstance(rules, Policy) else ():
            if found.setdefault(name, entry) != entry:
                raise PolicyError(f"operator policy: the operator files have different values for plugin_overrides.{name}")
    return found


def retention(layers: Sequence[Layer]) -> Retention:
    """The [retention] table of the operator files. Two files with a different value: the limit that keeps more applies, and a name must be the same."""
    if problem := invalid([layer for layer in layers if layer.name == "operator"]):
        raise PolicyError(problem)
    found: dict[str, Any] = {}
    for layer in layers:
        table: Any = layer.data.get("retention") or {}
        for key, value in table.items() if layer.name == "operator" else ():
            if key in found and isinstance(value, int):
                value = 0 if 0 in (value, found[key]) else max(value, found[key])
            elif found.get(key, value) != value:
                raise PolicyError(f"the operator files have different values for retention.{key}")
            found[key] = value
    return Retention(**found)


def cli_name(operator: Sequence[Layer]) -> str | None:
    """The program name that the operator files set. If one sets it, a wrong value in the files is an error."""
    names = [layer.data["cli_name"] for layer in operator if "cli_name" in layer.data]
    if not names:
        return None
    problem = invalid(operator) or ("the operator files have different values for cli_name" if names[0] != names[-1] else None)
    if problem:
        raise PolicyError(f"{problem}. Correct the policy: {' or '.join(map(str, operator_policy_paths()))}")
    return str(names[0])


def program() -> str:
    """The word that starts the command line, for a text that tells a person what to type."""
    with contextlib.suppress(PolicyError, RuntimeError):  # RuntimeError: the user has no home directory
        return cli_name(load_operator_layers(operator_policy_paths())) or "unop"
    return "unop"


def approval_drivers(layers: Sequence[Layer]) -> list[str]:
    """The drivers that the operator files name. The author cannot select one: the schema refuses the key."""
    return list(dict.fromkeys(str(layer.data["approval"]) for layer in layers
                              if layer.name == "operator" and layer.data.get("approval")))


def event_sinks(layers: Sequence[Layer]) -> list[str]:
    return list(dict.fromkeys(name for layer in layers for name in _parse(layer).events))


def _store() -> Path:
    return Path.home() / ".config/unop/accepted.jsonl"


def _entry(acceptance: Acceptance) -> str:
    return json.dumps([str(acceptance.workflow_path), acceptance.manifest_digest, acceptance.code_digest, *(["isolated"] if acceptance.isolated else [])])


def accept(acceptance: Acceptance) -> None:
    path = _store()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(_entry(acceptance) + "\n")


def is_accepted(acceptance: Acceptance) -> bool:
    """A version that can run with the rights of the user can also run isolated. The opposite is not true."""
    path = _store()
    entries = {_entry(acceptance), _entry(acceptance._replace(isolated=False))}
    return path.exists() and not entries.isdisjoint(path.read_text(encoding="utf-8").splitlines())
