"""The graph of a workflow: the plan of 'unop check', and the order of the steps from the syntax tree. It never executes the workflow."""

import ast
import contextlib
import hashlib
import json
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from unop import hooks, policy
from unop.manifest import Manifest, ManifestError, load
from unop.routes import END, edges
from unop_daemon.files import free
from unop_daemon.workspace import Rejected, Workspace, pack_names

type Function = ast.FunctionDef | ast.AsyncFunctionDef
STEP_DEFAULTS = {"retries": 0, "backoff_s": 0, "scope": "run", "key": None}
SIDECARS = ("config.toml", "routes.toml", "hooks.toml")
MAX_FIXTURES = 1024 * 1024
PARALLEL = {"gather", "wait", "as_completed", "create_task"}


def literal(node: ast.expr | None) -> Any:
    try:
        return ast.literal_eval(node) if node else None
    except (TypeError, ValueError):  # TypeError: {[]: 1}
        return ...


def functions(tree: ast.AST) -> list[Function]:
    return [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def step_call(function: Function) -> ast.Call | None:
    """The decorator @wf.step("id", ...)."""
    return next((item for item in function.decorator_list if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                 and item.func.attr == "step" and item.args and isinstance(literal(item.args[0]), str)), None)


class Flow:
    """The order of the calls in @wf.main. shortcut: it follows if, loops, try, and gather. It does not follow a call to a helper function."""

    def __init__(self, steps: Mapping[str, str]) -> None:
        self.steps = steps
        self.edges: dict[tuple[str, str], None] = {}

    def block(self, body: Iterable[ast.stmt], ends: set[str]) -> set[str]:
        for statement in body:
            ends = self.statement(statement, ends)
        return ends

    def statement(self, node: ast.stmt, ends: set[str]) -> set[str]:
        match node:
            case ast.If():
                ends = self.value(node.test, ends)
                return self.block(node.body, ends) | self.block(node.orelse, ends)
            case ast.For() | ast.AsyncFor():
                ends = self.value(node.iter, ends)
                return self.block(node.orelse, ends | self.block(node.body, ends))
            case ast.While():
                ends = self.value(node.test, ends)
                return self.block(node.orelse, ends | self.block(node.body, ends))
            case ast.Try() | ast.TryStar():
                done = self.block(node.body, ends)
                failed = [self.block(handler.body, ends | done) for handler in node.handlers]
                return self.block(node.finalbody, self.block(node.orelse, done).union(*failed))
            case ast.With() | ast.AsyncWith():
                for item in node.items:
                    ends = self.value(item.context_expr, ends)
                return self.block(node.body, ends)
            case ast.Match():
                ends = self.value(node.subject, ends)
                return ends.union(*(self.block(case.body, ends) for case in node.cases))
            case ast.Return():
                for end in self.value(node.value, ends) if node.value else ends:
                    self.edges[end, END] = None
                return set()
            case ast.Raise():
                return set()
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                return ends
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                ends = self.value(child, ends)
        return ends

    def value(self, node: ast.AST, ends: set[str]) -> set[str]:
        if isinstance(node, ast.IfExp):
            ends = self.value(node.test, ends)
            return self.value(node.body, ends) | self.value(node.orelse, ends)
        if isinstance(node, ast.BoolOp):
            for item in node.values:
                ends = ends | self.value(item, ends)
            return ends
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in PARALLEL and node.args:
            return set().union(*(self.value(item, ends) for item in node.args))
        if isinstance(node, (ast.Lambda, ast.expr_context)):
            return ends
        for child in ast.iter_child_nodes(node):
            ends = self.value(child, ends)
        return self.enter(name, ends) if isinstance(node, ast.Call) and (name := self.target(node)) else ends

    def target(self, call: ast.Call) -> str | None:
        if isinstance(call.func, ast.Name) and call.func.id in self.steps:
            return "step:" + self.steps[call.func.id]
        if isinstance(call.func, ast.Attribute) and call.func.attr == "subflow" and call.args and isinstance(name := literal(call.args[0]), str):
            return "flow:" + name
        return None

    def enter(self, node: str, ends: set[str]) -> set[str]:
        for end in ends - {node}:
            self.edges[end, node] = None
        return {node}


def _reached(function: Function, table: Mapping[str, Function], seen: set[str]) -> set[str]:
    """This function and the helper functions that it names."""
    seen.add(function.name)
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id in table and node.id not in seen and step_call(table[node.id]) is None:
            _reached(table[node.id], table, seen)
    return seen


def _agents(names: Iterable[str], table: Mapping[str, Function], tools: Mapping[str, Any]) -> list[dict[str, Any]]:
    found = []
    for name in sorted(names):
        for call in (node for node in ast.walk(table[name]) if isinstance(node, ast.Call)):
            if isinstance(call.func, ast.Attribute) and call.func.attr == "run" and isinstance(call.func.value, ast.Attribute) and call.func.value.attr == "agent":
                words = {item.arg: literal(item.value) for item in call.keywords if item.arg}
                prompt = literal(call.args[0] if call.args else next((item.value for item in call.keywords if item.arg == "prompt"), None))
                used = words.get("tools")
                found.append({"prompt": prompt[:300] if isinstance(prompt, str) else None, "line": call.lineno,
                              "model": model if isinstance(model := words.get("model"), str) else None,
                              "tools": [tools.get(item, {"tool": item, "gate": "unknown", "undo": None}) for item in used] if isinstance(used, (list, tuple)) else []})
    return found


def _route_text(route: Mapping[str, Any]) -> str:
    word = next((key for key in ("equals", "in", "gt", "lt", "exists") if key in route), None)
    sign = {"equals": "=", "in": "in", "gt": ">", "lt": "<"}
    if word is None:
        return "always"
    if word == "exists":
        return f"{route['field']} {'exists' if route['exists'] else 'is absent'}"
    return f"{route['field']} {sign[word]} {json.dumps(route[word], ensure_ascii=False)}"


def _tables(manifest: Manifest, key: str) -> list[dict[str, Any]]:
    """The tables with the file and the position of each one, in the order in which unop uses them."""
    file = manifest.workflow_path.with_name(f"{key}.toml")
    own: Any = tomllib.loads(file.read_text(encoding="utf-8")).get(key, []) if file.exists() else []
    layers: dict[str, Any] = {manifest.workflow_path.name: manifest.inline.get(key, []), "config.toml": manifest.config.get(key, []), file.name: own,
                              "workspace.toml": manifest.parent.get(key, [])}
    order = list(layers) if key == "routes" else ["workspace.toml", file.name, "config.toml", manifest.workflow_path.name]
    return [{"source": source, "index": index, "table": table} for source in order for index, table in enumerate(layers[source])]


def _where(manifest: Manifest, key: str) -> dict[str, dict[str, Any]]:
    """For [vars] and [connections]: the value of each name, and the file that sets it."""
    found: dict[str, dict[str, Any]] = {}
    layers: Any = (("workspace.toml", manifest.parent), ("config.toml", manifest.config), (manifest.workflow_path.name, manifest.inline))
    for source, layer in layers:
        for name, value in (layer.get(key) or {}).items():
            found[name] = {"value": value, "source": source}
    return found


def _hook_steps(hook: hooks.Hook, steps: list[dict[str, Any]]) -> list[str]:
    """The steps in which the hook can start. "..." in a target is text that only the run knows."""
    found = []
    for step in steps:
        subjects: list[tuple[str, str | None]] = []
        if hook.on.startswith("step."):
            subjects = [(step["name"], None)]
        elif hook.on.startswith("call."):
            subjects = [(f"{row['op']} {row['target']}", None) for row in step["requests"]]
            subjects += [(tool["tool"], tool["tool"]) for agent in step["agents"] for tool in agent["tools"]]
        if any(hooks.matches(hook, hook.on, *subject) for subject in subjects) or hook.on.startswith("agent.") and step["agents"]:
            found.append(step["id"])
    return found


def versions(path: Path) -> dict[str, str]:
    """The digest of each file that the studio can change. An absent file has the digest of no bytes."""
    return {name: hashlib.sha256(file.read_bytes() if (file := path.with_name(name)).exists() else b"").hexdigest() for name in (path.name, *SIDECARS)}


def _fixtures(path: Path) -> Any:
    file = path.with_name("fixtures.json")
    with contextlib.suppress(OSError, ValueError):
        if file.stat().st_size <= MAX_FIXTURES and isinstance(value := json.loads(file.read_text(encoding="utf-8")), dict):
            return value
    return {}


def build(workspace: Workspace, name: object) -> dict[str, Any]:
    path = workspace.workflow(name)
    plan = workspace.plan(name)
    try:
        manifest = load(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (ManifestError, SyntaxError) as error:
        raise Rejected(str(error)) from None
    found = functions(tree)
    table = {function.name: function for function in found}
    tools = {row["tool"]: row for row in plan["tools"]}
    connections = _where(manifest, "connections")
    packs = pack_names(manifest)
    steps: list[dict[str, Any]] = []
    for function in found:
        if (call := step_call(function)) is None:
            continue
        reached = _reached(function, table, set())
        settings = {item.arg: literal(item.value) for item in call.keywords if item.arg}
        steps.append({"id": f"step:{literal(call.args[0])}", "kind": "step", "name": literal(call.args[0]), "function": function.name, "line": function.lineno, "end": function.end_lineno,
                      "settings": {key: None if settings.get(key, default) is ... else settings.get(key, default) for key, default in STEP_DEFAULTS.items()},
                      "fixed": [key for key in STEP_DEFAULTS if settings.get(key) is ...],  # the code computes it: no form can change it
                      "requests": [row | {"secret_ref": connections.get(row["connection"], {}).get("value", {}).get("secret_ref"), "pack": packs.get(row["connection"])}
                                   for row in plan["requests"] if row["in"] in reached],
                      "agents": _agents(reached, table, tools)})
    routes = _tables(manifest, "routes")
    entry = next((function for function in found if any(isinstance(item, ast.Attribute) and item.attr == "main" for item in function.decorator_list)), None)
    flow = Flow({step["function"]: step["name"] for step in steps})
    nodes: list[dict[str, Any]] = [*steps]
    if entry:
        for end in flow.block(entry.body, set()):
            flow.edges[end, END] = None
    else:
        changes = edges(manifest.routes, [step["name"] for step in steps])
        for step in steps:
            own = [row for row in routes if row["table"].get("from") == step["name"]]
            source = f"route:{step['name']}" if own else step["id"]
            if own:
                rows = [{key: row["table"][key] for key in ("to", "join", "join_to") if key in row["table"]} | {"text": _route_text(row["table"])} for row in own]
                rows += [{"text": "otherwise", "to": change.target} for change in changes if change.source == step["name"] and change.route is None]
                nodes.append({"id": source, "kind": "route", "name": step["name"], "rows": rows})
                flow.edges[step["id"], source] = None
            for change in changes:
                if change.source == step["name"]:
                    flow.edges[source, END if change.target == END else f"step:{change.target}"] = None
    for flow_name, inner in plan["subflows"].items():
        child = manifest.subflows[flow_name].workflow_path
        nodes.append({"id": f"flow:{flow_name}", "kind": "subflow", "name": flow_name, "steps": inner["steps"], "requests": inner["requests"],
                      "path": child.relative_to(workspace.root).as_posix() if child.is_relative_to(workspace.root) else None})
    editable = {(row["source"], row["index"]) for row in _tables(manifest, "hooks")}
    counts: dict[str, int] = {}
    hook_rows = []
    for number, (_, hook) in enumerate(manifest.hooks):
        index = counts[hook.source] = counts.get(hook.source, -1) + 1
        known = (hook.source, index) in editable
        hook_rows.append({"id": f"hook:{number}", "kind": "hook", "on": hook.on, "match": hook.tool_pattern or hook.match, "source": hook.source,
                          "action": hook.command or hook.workflow or hook.prompt, "steps": _hook_steps(hook, steps),
                          "index": index if known and hook.source != "workspace.toml" else None})
    ids = {node["id"] for node in nodes}
    return {"workflow": manifest.name, "path": name, "versions": versions(path), "nodes": [*nodes, *hook_rows, {"id": END, "kind": "end"}],
            "edges": [edge for edge in flow.edges if edge[0] in ids and edge[1] in ids | {END}],
            "undo": [{"name": undo, "in": handler.name, "line": handler.lineno, "requests": [row for row in plan["requests"] if row["in"] in _reached(handler, table, set())]}
                     for handler in found for item in handler.decorator_list if isinstance(item, ast.Call) and getattr(item.func, "attr", "") == "undo"
                     and item.args and isinstance(undo := literal(item.args[0]), str)],
            "main": entry is not None, "can_run": free(manifest) or policy.is_accepted(policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest)), "vars": _where(manifest, "vars"), "connections": connections, "routes": routes, "hooks": _tables(manifest, "hooks"),
            "problems": plan["problems"], "warnings": plan["warnings"], "summary": plan["summary"], "fixtures": _fixtures(path),
            "rules": [row["rule"] for row in plan["plugins"] if row.get("rule")],  # who must approve
            "source": {name: file.read_text(encoding="utf-8") for name in (path.name, *SIDECARS) if (file := path.with_name(name)).exists()}}
