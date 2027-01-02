"""The Authority & Flow Plan. It reads the syntax tree and never executes the workflow."""

import ast
import contextlib
import ipaddress
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import policy, routes
from .contracts import ConnectionDriver, Json, Request, Risk
from .defaults import oauth
from .defaults.http import is_public
from .defaults.secrets import SCHEMES, LocalSecretProvider
from .manifest import Manifest, authored, webhook
from .plugins import Absent, PluginError, discover, planned_driver, problem as plugin_problem, risk as risk_of, start
from .schema import BUILT_IN
from .term import visible

SHORT = 6  # characters
FREE = ("env", "headers")  # tables with names that the author selects. Their values are often secrets
MAX_SETTING, MAX_SETTINGS = 300, 2000  # characters of one setting, and of the line of one plugin

type Function = ast.FunctionDef | ast.AsyncFunctionDef


def _literal(node: ast.expr | None) -> Any:
    try:
        return ast.literal_eval(node) if node else None
    except (TypeError, ValueError):  # TypeError: {[]: 1}
        return None


def _path(node: ast.expr) -> tuple[str, bool]:
    """Return the path with "..." for each value that is not a literal, and True if the path is fully literal."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _path(node.left), _path(node.right)
        return left[0] + right[0], left[1] and right[1]
    if isinstance(node, ast.JoinedStr):
        parts = [str(part.value) if isinstance(part, ast.Constant) else "..." for part in node.values]
        return "".join(parts), all(isinstance(part, ast.Constant) for part in node.values)
    value = _literal(node)
    return (value, True) if isinstance(value, str) else ("...", False)


def _unset(value: Any) -> set[str]:
    """Names of the env:// references that this environment does not have. Never a value."""
    if isinstance(value, str):
        name = value.removeprefix("env://")
        return {name} if name != value and not os.environ.get(name) else set()
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return {name for item in items for name in _unset(item)}


def _too_short(value: Any) -> set[str]:
    """The env:// and file:// references of connections with a value that redaction would also find in usual text. Never a value."""
    found = set()
    for table in value.values():
        ref = str(table.get("secret_ref") or "")
        if ref.startswith("env://") or ref.startswith("file://") and (path := Path(ref.removeprefix("file://"))).is_file() and path.stat().st_size < 64:
            with contextlib.suppress(LookupError, OSError, ValueError):
                if len(LocalSecretProvider().resolve(ref, origin="")) < SHORT:
                    found.add(ref)
    return found


def _without_login(connections: Any) -> set[str]:
    names = {str(table.get("secret_ref") or "").removeprefix("oauth://") for table in connections.values() if str(table.get("secret_ref")).startswith("oauth://")}
    return names - set(oauth.profiles())


def _private(url: str) -> bool:
    """True for localhost and for a private address. A different name can also resolve to one: only the run knows."""
    host = urlsplit(url).hostname or ""
    try:
        return host == "localhost" or not is_public(host)
    except ValueError:  # a name
        return False


def _plaintext(connection: Any) -> bool:
    """True if a secret would go over http to a different computer."""
    url = urlsplit(connection["base_url"])
    try:
        local = url.hostname == "localhost" or ipaddress.ip_address(url.hostname or "").is_loopback
    except ValueError:  # a name
        local = False
    return bool(connection.get("secret_ref")) and url.scheme == "http" and not local


def _shown(value: Any, clear: bool) -> Any:
    """One setting without a secret. clear=False: a text can be a secret, thus only a reference is shown."""
    if isinstance(value, dict):
        return {_line(key): _shown(item, clear and key not in FREE) for key, item in value.items()}
    if isinstance(value, list):
        return [_shown(item, clear) for item in value]
    if not isinstance(value, str) or value.startswith(("env://", "file://")):
        return value if isinstance(value, (bool, int, float)) else _line(str(value))
    if value.startswith(("http://", "https://")):
        url = urlsplit(value)
        return _line(f"{url.scheme}://{url.netloc.rpartition('@')[2]}")
    return _line(value) if clear else "..."


def _line(text: str) -> str:
    return "".join(character if character.isprintable() else " " for character in text)


def _settings(name: str, value: Any, clear: bool) -> dict[str, Json]:
    """A nested table gives one entry for each value: quorum.required = 2."""
    clear = clear and name.rpartition(".")[2] not in FREE
    if isinstance(value, dict):
        return {key: item for inner, part in value.items() for key, item in _settings(f"{name}.{inner}", part, clear).items()}
    shown = _shown(value, clear)
    text = shown if isinstance(shown, str) else json.dumps(shown, ensure_ascii=False)
    return {_line(name): shown if len(text) <= MAX_SETTING else text[:MAX_SETTING] + "..."}


def _chosen(manifest: Manifest, layers: Sequence[policy.Layer]) -> list[tuple[str, str]]:
    """The kind and the name of each plugin that the files select."""
    chosen = [(seam, str(name)) for seam in ("runner", "session", "trigger") if (name := manifest.data.get(seam))]
    chosen += [("approval", name) for name in policy.approval_drivers(layers)] + [("events", name) for name in policy.event_sinks(layers)]
    connections: Any = manifest.data.get("connections") or {}
    chosen += [("connection", name) for name in sorted({str(row.get("type", "http")) for row in connections.values()} - {"http"})]
    return chosen + [("secret", name) for name in sorted({str(row["secret_ref"]).partition("://")[0] for row in connections.values() if row.get("secret_ref")}.difference(SCHEMES))]


def used(manifest: Manifest, layers: Sequence[policy.Layer]) -> list[str]:
    """The IDs of the plugins that a run of this workflow needs, without its subflows."""
    listed: Any = manifest.data.get("tools") or []
    found = [f"{kind}:{name}" for kind, name in _chosen(manifest, layers)] + [f"tools:{name.partition('__')[0]}" for name in map(str, listed) if "__" in name]
    found += [f"{kind}:{name}" for kind in ("executor", "storage") for layer in layers if layer.name == "operator" and (name := layer.data.get(kind))]
    found += [pack.ref for pack in manifest.packs if pack.file is None] + ["folder:" + name for name in _readers() if manifest.folder.files]
    return [name for name in dict.fromkeys(found) if name not in BUILT_IN]


def _readers() -> list[str]:
    return [name.removeprefix("folder:") for name in discover() if name.startswith("folder:")]


def _blocked(manifest: Manifest, layers: Sequence[policy.Layer], *skip: str) -> list[str]:
    return [reason for name in used(manifest, layers) if name.partition(":")[0] not in skip and (reason := plugin_problem(name, layers))]


def refused(manifest: Manifest, layers: Sequence[policy.Layer], *skip: str) -> list[str]:
    """Why plugins of this workflow and of its subflows cannot load. skip: kinds that this command does not use."""
    found = _blocked(manifest, layers, *skip)
    for child in manifest.subflows.values():
        found += refused(child, policy.flow_layers(layers, child.data, authored(child)), *skip)
    return list(dict.fromkeys(found))


def _plugins(manifest: Manifest, layers: Sequence[policy.Layer]) -> list[Json]:
    """The selected plugins with their settings. Of a URL, only the origin: the path can be a secret.

    In a nested table, a text is shown for an approval driver only. The operator must see its gates. For the others it can be a secret.
    """
    found: list[Json] = []
    for seam, name in _chosen(manifest, layers):
        approval = seam == "approval"
        settings: dict[str, Json] = {}
        for key, value in policy.plugin_table(policy.operator_files(layers) if approval else layers, name).items():
            settings |= _settings(key, value, approval or not isinstance(value, dict))
        row: dict[str, Json] = {"seam": seam, "name": name, "settings": settings}
        found.append(row | (_rule(name, layers) if approval else {}))
    return found


def _rule(name: str, layers: Sequence[policy.Layer]) -> dict[str, Json]:
    """The rule of a driver of several gates, in words."""
    with contextlib.suppress(PluginError):  # it is one of the problems
        if explain := getattr(start("approval", name, policy.operator_files(layers), layers), "explain", None):
            return {"rule": _line(str(explain()))}
    return {}


def _local_modules(tree: ast.AST, folder: Path) -> list[str]:
    """The files and folders beside the workflow that it imports. A name that only the run makes is not found."""
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    found = []
    for name in sorted({name.partition(".")[0] for name in names}):
        if (folder / name).is_dir() and next((folder / name).rglob("*.py"), None):
            found.append(f"{name}/")
        elif (folder / f"{name}.py").is_file():
            found.append(f"{name}.py")
    return found


def _broken_gate(name: str, layers: Sequence[policy.Layer]) -> str | None:
    """Construct an approval driver. By contract, this has no effect."""
    try:
        start("approval", name, policy.operator_files(layers), layers)
    except PluginError as error:
        return str(error)
    return None


def _decorators(function: Function) -> list[tuple[str, ast.Call]]:
    return [(d.func.attr, d) for d in function.decorator_list if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)]


def build(manifest: Manifest, layers: Sequence[policy.Layer]) -> dict[str, Json]:
    """Return the steps, connections, requests, tools, undo handlers, and problems of a workflow."""
    connections: Any = manifest.data.get("connections") or {}
    steps: list[Json] = []
    undos: list[Json] = []
    tools: list[Json] = []
    requests: list[Json] = []
    approvals: list[Json] = []
    problems: list[Json] = []
    if problem := policy.invalid(layers):
        problems.append(problem)
        connections = {}
    else:
        problems += _blocked(manifest, layers)
        problems += [broken for name in policy.approval_drivers(layers) if (broken := _broken_gate(name, layers)) and broken not in problems]
    connectors: dict[str, ConnectionDriver] = {}
    absent: list[str] = []
    for name, rule in connections.items():
        connectors[name] = connector = planned_driver(rule.get("type", "http"), layers, name)
        valid = getattr(connector, "operations", None)
        problems += [f"connection {name}: {rule.get('type')} has no operation {op}. Its operations are {', '.join(valid)}"
                     for op in rule["methods"] if valid and op.upper() not in valid]
        if isinstance(connector, Absent) and not plugin_problem(f"connection:{connector.type}", layers):
            absent.append(f"connection {name}: a real run needs a plugin that provides connection:{connector.type}")
    needed: list[tuple[str, str | None]] = []
    tree = ast.parse(manifest.workflow_path.read_text(encoding="utf-8"), str(manifest.workflow_path))
    functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    undo_functions = {f.name for f in functions if any(name == "undo" for name, _ in _decorators(f))}
    tool_contexts = {f.name: f.args.args[0].arg for f in functions if f.args.args and any(name == "tool" for name, _ in _decorators(f))}
    for function in functions:
        for name, call in _decorators(function):
            words = {k.arg: _literal(k.value) for k in call.keywords}
            if name == "step" and call.args:
                steps.append(_literal(call.args[0]))
            elif name == "undo" and call.args:
                undos.append(_literal(call.args[0]))
            elif name == "tool":
                risk: Risk = "read" if words.get("risk") == "read" else "mutate"
                decision = policy.decide_tool(layers, function.name, risk)
                tools.append({"tool": function.name, "risk": risk, "gate": decision.gate, "undo": words.get("undo"),
                              "reason": decision.reason})
                needed.append((function.name, words.get("undo")))
                if risk == "mutate" and not words.get("undo") and not words.get("irreversible"):
                    problems.append(f"tool {function.name}: no undo handler and not irreversible")
        for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
            if isinstance(call.func, ast.Attribute) and call.func.attr == "approve":
                given = {k.arg: k.value for k in call.keywords}
                if reason := call.args[0] if call.args else given.get("reason"):
                    added = given.get("driver")
                    driver, literal = (None, False) if added is None or isinstance(added, ast.Constant) and added.value is None else _path(added)
                    approvals.append({"in": function.name, "reason": _path(reason)[0], "driver": driver})
                    if function.name in undo_functions:
                        problems.append(f"{function.name}: an undo handler cannot use ctx.approve")
                    if literal and driver not in policy.approval_drivers(layers) and (broken := _broken_gate(str(driver), layers)):
                        problems.append(f"{function.name}: {broken}")
                continue
            if not isinstance(call.func, ast.Attribute) or call.func.attr != "request" or len(call.args) < 3:
                continue
            if function.name in tool_contexts and getattr(call.func.value, "id", None) == tool_contexts[function.name]:
                problems.append(f"tool {function.name}: the context of a tool has only call_id and record_undo. Send the request in the step, after ctx.agent.run")
                continue
            connection, op = _literal(call.args[0]), _literal(call.args[1])
            if not isinstance(connection, str) or not isinstance(op, str):
                problems.append(f"{function.name}: the connection or the method is not a literal")
                continue
            if connection not in connections:
                problems.append(f"{function.name}: the manifest has no connection {connection}")
                continue
            words = {k.arg: _literal(k.value) for k in call.keywords}
            path, complete = _path(call.args[2])
            rule = connections[connection]
            request = Request(connection, op.upper(), policy.target(rule, path), {}, rule.get("secret_ref"))
            risk = risk_of(connectors[connection], request, bool(words.get("undo") or words.get("irreversible")))
            decision = policy.decide(layers, request, risk)
            gate = decision.gate if complete or decision.gate != "deny" else "unknown"
            requests.append({"in": function.name, "connection": connection, "op": request.op, "target": request.target, "gate": gate,
                             "undo": words.get("undo"), "irreversible": bool(words.get("irreversible"))})
            needed.append((function.name, words.get("undo")))
            if gate == "deny":
                problems.append(f"{function.name}: {decision.reason}")
            if risk == "mutate" and function.name not in undo_functions and not any(
                    k.arg in ("undo", "irreversible", None) for k in call.keywords):
                problems.append(f"{function.name}: {op} has no undo handler and is not irreversible")
    names = {f.name: _literal(d.args[0]) for f in functions for kind, d in _decorators(f) if kind == "undo" and d.args}
    free = {row["undo"] for row in [*requests, *tools] if row["gate"] == "allow" and row["undo"]}  # type: ignore[index, call-overload]
    late: list[str] = []
    for row in requests:
        if row["gate"] == "ask" and row["in"] in names:  # type: ignore[index, call-overload, operator]
            if names[row["in"]] in free:  # type: ignore[index, call-overload]
                late.append(f"undo {names[row['in']]}: {row['op']} needs an approval, because the call that it undoes needs none. "  # type: ignore[index, call-overload]
                            f"Without a terminal this undo fails. The operator can permit it: gates = {{ {row['op']} = \"allow\" }}")  # type: ignore[index, call-overload]
            else:
                row["gate"] = "allow"  # type: ignore[index, call-overload]
    listed: Any = manifest.data.get("tools") or []
    denied: list[str] = []
    for name in listed if not problems else ():
        if name == "skill" and manifest.folder.skills:
            decision = policy.decide_tool(layers, name, "read")
            tools.append({"tool": name, "risk": "read", "gate": decision.gate, "undo": None, "reason": decision.reason})
        elif "__" in name and name not in {function.name for function in functions}:
            decision = policy.decide_tool(layers, name, "mutate")
            tools.append({"tool": name, "risk": "plugin", "gate": decision.gate, "undo": None, "reason": decision.reason})
            if decision.gate == "deny":
                denied.append(f"agent tool {name}: {decision.reason}")
    for name, connection in connections.items():
        if connection.get("type", "http") == "http":
            try:
                policy.origin(connection["base_url"])
            except ValueError:
                problems.append(f"connection {name}: base_url {connection['base_url']} is not an HTTP address. Write it with https:// or http://, for example https://api.example.com")
    problems += [f'connection {name}: base_url {connections[name]["base_url"]} has a placeholder. Write [connections.{name}] with use = "{name}" and your base_url'
                 for name in dict.fromkeys(str(row["connection"]) for row in requests) if re.search(r"\{[^}]*\}", connections[name]["base_url"])]  # type: ignore[index, call-overload]
    problems += [f"{name}: undo handler {undo} is not registered. Write @wf.undo(\"{undo}\") above the function that undoes the call" if isinstance(undo, str) else
                 f'{name}: undo needs the text of @wf.undo("..."), such as undo="NAME", not {undo!r}' for name, undo in needed if undo and undo not in undos]
    problems += routes.problems(manifest.routes, [str(step) for step in steps])
    if manifest.routes and any(name == "main" or isinstance(d, ast.Attribute) and d.attr == "main"
                               for f in functions for d in f.decorator_list for name in [getattr(d, "id", "")]):
        problems.append("routes need a workflow without @wf.main")
    proxy = None if policy.invalid(layers) else policy.proxy(layers)
    warnings: list[Json] = [f"environment variable {name} is not set (env://{name})" for name in sorted(_unset(manifest.data) | _unset(proxy and proxy.auth_ref))]
    warnings += [f"the secret {ref} is shorter than {SHORT} characters. unop hides this text in each log and output, also where it is not the secret. Use a longer secret"
                 for ref in sorted(_too_short(connections))]
    if local := _local_modules(tree, manifest.workflow_path.parent):
        warnings.append(f"the workflow imports {', '.join(local)}, and code_digest does not cover local modules. unop does not ask again after a change there. "
                        "Read them before you accept, or put the code into the workflow file")
    warnings += [f"pack {pack.ref}: unop ignores {', '.join(pack.ignored)}. Only the operator policy can set this" for pack in manifest.packs if pack.ignored]
    warnings += absent
    warnings += [f"there is no OAuth profile {name}. In a terminal: unop oauth login {name}" for name in sorted(_without_login(connections))]
    warnings += [*dict.fromkeys(late), *denied]
    if not problems:
        others = "" if len(connections) < 2 else " A policy with one [connections.*] table must have them all: " + ", ".join(connections)
        warnings += [f"connection {name} has a private address, and a run will fail. The operator permits it in {policy.operator_policy_paths()[0]}: copy [connections.{name}] with its base_url, methods, paths, and secret_ref, and add allow_private_network = true.{others}"
                     for name in dict.fromkeys(str(row["connection"]) for row in requests)  # type: ignore[index, call-overload]
                     if connections[name].get("type", "http") == "http" and _private(connections[name]["base_url"])
                     and not policy.allows(layers, name, "allow_private_network")]
        warnings += [f"connection {name} has a secret and an http address. Use https, or the operator policy must set allow_insecure_http = true for it"
                     for name in dict.fromkeys(str(row["connection"]) for row in requests)  # type: ignore[index, call-overload]
                     if connections[name].get("type", "http") == "http" and _plaintext(connections[name])
                     and not policy.allows(layers, name, "allow_insecure_http")]
    if (remote := webhook(manifest)) and not re.fullmatch(r"[A-Za-z0-9_-]+", remote[0]):
        problems.append(f"webhook: the workflow name {remote[0]} cannot be in an address. Set name in [webhook]")
    folder = manifest.folder
    flows: dict[str, Json] = {}
    for flow, child in manifest.subflows.items():
        inner: Any = build(child, policy.flow_layers(layers, child.data, [
            policy.Layer("parent", child.parent), policy.Layer("workspace", child.config), policy.Layer("workflow", child.inline)]))
        flows[flow] = inner
        problems += [f"{flow}: {problem}" for problem in inner["problems"] if problem not in problems]
        warnings += [f"{flow}: {warning}" for warning in inner["warnings"]]
    return {"workflow": manifest.name, "path": str(manifest.workflow_path), "code_digest": manifest.code_digest,
            "manifest_digest": manifest.manifest_digest, "steps": steps, "connections": connections, "requests": requests, "approvals": approvals,
            "tools": tools, "undo_handlers": undos, "undo_functions": sorted(undo_functions), "runner": manifest.data.get("runner"), "subflows": flows,
            "webhook": {"route": f"/hooks/{hook[0]}", "secret_ref": hook[1]} if (hook := webhook(manifest)) else None,
            "plugins": [] if policy.invalid(layers) else _plugins(manifest, layers),
            "proxy": {"url": proxy.url, "secret_ref": proxy.auth_ref, "no_proxy": list(proxy.direct)} if proxy else None,
            "overrides": [] if policy.invalid(layers) else [{"id": name, "entrypoint": entry} for name, entry in policy.overrides(layers).items()],
            "hooks": [{"on": hook.on, "match": hook.tool_pattern or hook.match, "source": hook.source,
                       "action": hook.command or hook.workflow or hook.prompt} for _, hook in manifest.hooks],
            "routes": [route.table() for route in manifest.routes],
            "folder": {"instructions": len(folder.instructions), "rules": [rule.name for rule in folder.rules],
                       "skills": list(folder.skills), "agents": list(folder.agents), "commands": list(folder.commands),
                       "mcp": list(folder.mcp), "unused": list(folder.unused)},
            "packs": [{"pack": pack.ref, "digest": pack.digest, "connections": list(pack.connections)} for pack in manifest.packs],
            "aliases": [{"name": alias.name, "use": alias.use, "source": alias.source, "changes": list(alias.changes)} for alias in manifest.aliases],
            "problems": problems,
            "warnings": warnings}


def _rows(rows: Sequence[Sequence[str]], indent: str = "  ") -> list[str]:
    rows = [[visible(cell) for cell in row] for row in rows]
    widths = [max(map(len, column)) for column in zip(*rows)]
    return [(indent + "  ".join(cell.ljust(width) for cell, width in zip(row, widths))).rstrip() for row in rows]


def table(rows: Sequence[Sequence[str]], indent: str = "  ") -> str:
    return "\n".join(_rows(rows, indent))


def render(plan: Any) -> str:
    def undo(row: Any) -> str:
        return f"undo {row['undo']}" if row["undo"] else "IRREVERSIBLE" if row.get("irreversible") else "-"

    lines = [f"Authority & Flow Plan: {plan['workflow']}", f"  file      {plan['path']}", f"  code      {plan['code_digest']}",
             f"  manifest  {plan['manifest_digest']}", "", "Steps", *[f"  {i}. {step}" for i, step in enumerate(plan["steps"], 1)]]
    if plan["connections"]:
        lines += ["", "Connections", *_rows([(name, c["base_url"], ",".join(c["methods"]), ", ".join(c["paths"]),
                                              (c.get("secret_ref") or "no secret") + (f" in {c['secret_header']}" if c.get("secret_header") else "")
                                              + (f", expects {c['expect_content_type']}" if c.get("expect_content_type") else "")
                                              + "".join(f", {key}: {value}" for key, value in (c.get("headers") or {}).items())) for name, c in plan["connections"].items()])]
    if proxy := plan["proxy"]:
        lines += ["", "Proxy of the operator, for HTTP connections", f"  {proxy['url']}  {proxy['secret_ref'] or 'no secret'}" + (f"  not for {', '.join(proxy['no_proxy'])}" if proxy["no_proxy"] else "")]
    if plan["overrides"]:
        lines += ["", "Plugin overrides of the operator", *_rows([(row["id"], row["entrypoint"]) for row in plan["overrides"]])]
    if plan["packs"]:
        lines += ["", "Connection packs", *_rows([(p["pack"], f"sha256 {p['digest'][:16]}", ", ".join(p["connections"])) for p in plan["packs"]])]
        lines += [f"  {a['name']} is {a['use']} of a pack" + (f", with its own {', '.join(a['changes'])}" if a["changes"] else "") + f" ({a['source']})" for a in plan["aliases"]]
    if plan["requests"]:
        def gate(row: Any) -> str:
            return "WITH THE UNDO" if row["gate"] == "allow" and row["in"] in plan["undo_functions"] else str(row["gate"].upper())

        lines += ["", "Requests", *_rows([(r["in"], r["op"], r["target"], gate(r), undo(r)) for r in plan["requests"]])]
    if plan["approvals"]:
        lines += ["", "Approvals that the workflow asks for", *_rows([(a["in"], json.dumps(a["reason"]), f"driver {a['driver']}" if a["driver"] else "-") for a in plan["approvals"]])]
    if plan["tools"]:
        lines += ["", "Agent tools", *_rows([(t["tool"], t["risk"], t["gate"].upper(), undo(t)) for t in plan["tools"]])]
        if any(t["risk"] == "plugin" and t["gate"] == "ask" for t in plan["tools"]):
            lines += ["  A plugin tool does not ask if its plugin settings say that it only reads. The plan does not start the plugin."]
    if plan["undo_handlers"]:
        lines += ["", "Undo handlers", *[f"  {name}" for name in plan["undo_handlers"]]]
    if plan["plugins"]:
        texts = [" ".join(f"{key}={value}" for key, value in p["settings"].items()) for p in plan["plugins"]]
        lines += ["", "Plugins", *_rows([(p["seam"], p["name"], text if len(text) <= MAX_SETTINGS else text[:MAX_SETTINGS] + "...")
                                         for p, text in zip(plan["plugins"], texts)])]
        lines += ["", "Who approves", *[f"  {row['rule']}" for row in plan["plugins"] if "rule" in row]] if any("rule" in row for row in plan["plugins"]) else []
    if hook := plan["webhook"]:
        lines += ["", "Webhook of unop-daemon", f"  POST {hook['route']}   signed with {hook['secret_ref']}"]
    folder = plan["folder"]
    if supplied := [(key, ", ".join(folder[key])) for key in ("rules", "skills", "agents", "commands", "mcp") if folder[key]]:
        lines += ["", "Agent folder", *_rows(supplied)]
    if folder["unused"]:
        lines += ["", "Agent folder items that unop does not use", *[f"  {item}" for item in folder["unused"]]]
    if plan["hooks"]:
        lines += ["", "Hooks", *_rows([(h["on"], h["match"], str(h["action"]), h["source"]) for h in plan["hooks"]])]
    if plan["routes"]:
        lines += ["", "Routes", *["  " + routes.text(route) for route in plan["routes"]]]
    for name, inner in plan["subflows"].items():
        lines += ["", f"Subflow {name}", *["  " + line for line in render({**inner, "problems": [], "warnings": [], "proxy": None, "overrides": []}).splitlines()]]
    if plan["warnings"]:
        lines += ["", "Warnings", *[f"  {warning}" for warning in plan["warnings"]]]
    if plan["problems"]:
        lines += ["", "Problems", *[f"  {problem}" for problem in plan["problems"]]]
    return "\n".join(map(visible, lines))  # the names and texts are of the author
