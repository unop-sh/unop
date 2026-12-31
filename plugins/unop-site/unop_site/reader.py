"""Read a workspace without the execution of workflow code: the manifests, the plan of 'unop check', and the syntax tree."""

import ast
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from unop import plan, policy, routes, runtime
from unop.manifest import Manifest, ManifestError, is_workflow, load

MAX_FILES = 20_000
MAX_SOURCE = 1024 * 1024
SKIP = {"node_modules", "__pycache__", "outputs"}


@dataclass
class Node:
    """One step or one subflow of the diagram."""

    key: str
    label: str
    kind: str  # step, subflow, start, end
    gate: str = ""


@dataclass
class Flow:
    """The diagram. exact: the kernel follows these edges. If not, the code of main decides."""

    nodes: list[Node] = field(default_factory=list)
    edges: list[tuple[str, str, str]] = field(default_factory=list)
    exact: bool = True


@dataclass
class Page:
    path: str  # relative to the workspace
    slug: str
    name: str
    error: str = ""
    summary: str = ""
    plan: Any = None
    flow: Flow = field(default_factory=Flow)
    models: list[str] = field(default_factory=list)
    variables: list[str] = field(default_factory=list)
    used_by: list[str] = field(default_factory=list)
    uses: dict[str, str] = field(default_factory=dict)  # name of the subflow: path


def _files(root: Path) -> Iterator[Path]:
    count = 0
    for directory, names, files in os.walk(root):
        names[:] = sorted(name for name in names if not name.startswith(".") and name not in SKIP)
        count += len(files)
        if count > MAX_FILES:
            raise ManifestError(f"{root} has more than {MAX_FILES} files. Use the directory of the workflows")
        yield from (Path(directory, name) for name in sorted(files) if name.endswith(".py"))


def _is_workflow(path: Path, root: Path) -> bool:
    try:
        if not path.resolve().is_relative_to(root) or path.stat().st_size > MAX_SOURCE:
            return False
        source = path.read_bytes()
    except OSError:
        return False
    return is_workflow(source)


def _steps(tree: ast.Module) -> tuple[dict[str, tuple[str, str]], ast.AsyncFunctionDef | ast.FunctionDef | None]:
    """Map each step function to its step ID and first line of text. Also return the function with @wf.main."""
    steps: dict[str, tuple[str, str]] = {}
    main = None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            call = decorator.func if isinstance(decorator, ast.Call) else decorator
            if not isinstance(call, ast.Attribute):
                continue
            if call.attr == "main":
                main = node
            elif call.attr == "step" and isinstance(decorator, ast.Call) and decorator.args and isinstance(decorator.args[0], ast.Constant):
                steps[node.name] = str(decorator.args[0].value), (ast.get_docstring(node) or "").partition("\n")[0]
    return steps, main


def _condition(route: dict[str, Any]) -> str:
    words = {"equals": "=", "in": "in", "gt": ">", "lt": "<", "exists": "exists ="}
    return next((f"{route['field']} {sign} {route[key]}" for key, sign in words.items() if key in route), "")


def _flow(built: Any, source: str) -> Flow:
    steps, main = _steps(ast.parse(source))
    gates: dict[str, str] = {}
    for request in built["requests"]:
        if request["in"] in steps:
            name = steps[request["in"]][0]
            gates[name] = "ask" if "ask" in (gates.get(name), request["gate"]) else request["gate"]
    order = [str(step) for step in built["steps"]]
    flow = Flow([Node("start", "start", "start")], exact=main is None)
    keys: dict[str, str] = {}

    def add(kind: str, name: str) -> str:
        key = keys.get(f"{kind} {name}")
        if key is None:
            key = keys[f"{kind} {name}"] = f"n{len(keys)}"
            flow.nodes.append(Node(key, name, kind, gates.get(name, "") if kind == "step" else ""))
        return key

    if main is None:
        for step in order:
            add("step", step)
        first = add("step", order[0]) if order else "end"
        flow.edges.append(("start", first, ""))
        for edge in routes.edges([routes.RouteTable.model_validate(route) for route in built["routes"]], order):
            route = built["routes"][edge.route] if edge.route is not None else {}
            words = [_condition(route) if route else "else" if any(item["from"] == edge.source for item in built["routes"]) else "",
                     "in parallel" if isinstance(route.get("to"), list) else "", f"join {edge.join}" if edge.join else ""]
            flow.edges.append((keys[f"step {edge.source}"], keys.get(f"step {edge.target}", "end"), ", ".join(filter(None, words))))
    else:
        last = "start"
        calls = sorted((node for node in ast.walk(main) if isinstance(node, ast.Call)), key=lambda node: (node.end_lineno or 0, node.end_col_offset or 0))
        for call in calls:  # an argument ends before its call, thus the inner call comes first
            if isinstance(call.func, ast.Name) and call.func.id in steps:
                key = add("step", steps[call.func.id][0])
            elif isinstance(call.func, ast.Attribute) and call.func.attr == "subflow" and call.args and isinstance(call.args[0], ast.Constant):
                key = add("subflow", str(call.args[0].value))
            else:
                continue
            if key != last and (last, key, "") not in flow.edges:
                flow.edges.append((last, key, ""))
            last = key
        flow.edges.append((last, "end", ""))
    flow.nodes.append(Node("end", "end", "end"))
    return flow


def _build(item: Manifest) -> Any:
    """The plan of 'unop check', with the operator policy of this computer."""
    for part in item.tree():
        if problem := policy.invalid(runtime.authored(part)):
            raise ManifestError(problem)
    operator = policy.load_operator_layers(policy.operator_policy_paths())
    built: Any = plan.build(item, [*operator, policy.accepted_layer(operator, item.data), *runtime.authored(item)])
    # A variable that is not set on this computer is not a fact about the workflow.
    built["warnings"] = [text for text in built["warnings"] if not str(text).startswith(("environment variable ", "the secret "))]
    return built


def references(value: Any) -> set[str]:
    """All env:// references of a manifest."""
    if isinstance(value, str):
        return {value.removeprefix("env://")} if value.startswith("env://") else set()
    items: Sequence[Any] = list(value.values()) if isinstance(value, dict) else value if isinstance(value, list) else ()
    return {name for item in items for name in references(item)}


def read(root: Path) -> tuple[list[Page], set[str]]:
    """Return one page for each workflow, and the names of the environment variables that hold secrets."""
    root = root.resolve()
    pages: dict[str, Page] = {}
    names: set[str] = set()
    used: set[str] = {"index"}
    for path in _files(root):
        if not _is_workflow(path, root):
            continue
        relative = path.relative_to(root).as_posix()
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", relative.removesuffix(".py").removesuffix("/workflow")).strip("-") or "workflow"
        while slug.lower() in used:  # also for a file system that ignores the case
            slug += "_"
        used.add(slug.lower())
        page = pages[relative] = Page(relative, slug, path.stem)
        try:
            item = load(path)
            source = path.read_text(encoding="utf-8")
            page.name, page.plan = item.name, _build(item)
            page.flow = _flow(page.plan, source)
            page.summary = ast.get_docstring(ast.parse(source)) or ""
            page.models = [str(value) for value in (item.data.get("runner"), item.data.get("model")) if value]
            table = item.data.get("vars")
            page.variables = sorted(table) if isinstance(table, dict) else []
            page.uses = {name: child.workflow_path.relative_to(root).as_posix() for name, child in item.subflows.items()}
            names |= references(item.data)
        except (ManifestError, policy.PolicyError, OSError, SyntaxError, ValueError, RecursionError) as error:
            page.error = str(error).replace(f"{root}/", "")
    for page in pages.values():
        for target in page.uses.values():
            if target in pages:
                pages[target].used_by.append(page.path)
    return list(pages.values()), names
