"""GET /api/openapi.json of the hub: it has each address of server.py."""

import ast
import itertools
import re
from pathlib import Path
from typing import Any

from unop_hub import openapi, server
from unop_ui import users


def routes(function: ast.AST, method: str = "", prefix: str = "") -> set[str]:
    """The addresses in the match statements of a function, with {} for each name. A pattern with * leads to a different function."""
    found: set[str] = set()
    for case in (case for node in ast.walk(function) if isinstance(node, ast.Match) for case in node.cases):
        if not isinstance(case.pattern, ast.MatchSequence) or any(isinstance(part, ast.MatchStar) for part in case.pattern.patterns):
            continue
        choices = [[None] if isinstance(part, ast.MatchAs) and part.pattern is None else [ast.literal_eval(node.value) for node in ast.walk(part)
                   if isinstance(node, ast.MatchValue)] for part in case.pattern.patterns]
        for words in itertools.product(*choices):
            verb, *rest = words if not method else (method, *words)
            found.add(f"{verb} {prefix}/" + "/".join("{}" if word is None else word for word in rest))
    return found


def references(value: Any) -> set[str]:
    if isinstance(value, dict):
        return {value["$ref"]} if "$ref" in value else set().union(*map(references, value.values()), set())
    return set().union(*map(references, value), set()) if isinstance(value, list) else set()


def well_formed(document: Any) -> None:
    ids = [operation["operationId"] for item in document["paths"].values() for operation in item.values()]
    assert document["openapi"].startswith("3.1") and len(ids) == len(set(ids))
    assert all(ref.rsplit("/", 1)[1] in document["components"]["schemas"] for ref in references(document))
    for path, item in document["paths"].items():
        for operation in item.values():
            assert re.findall(r"{(\w+)}", path) == [part["name"] for part in operation["parameters"] if part["in"] == "path"]
            assert operation["summary"] and any(code[0] in "23" for code in operation["responses"])


def test_the_document_has_each_address() -> None:
    document = openapi.build()
    well_formed(document)
    tree = ast.parse(Path(server.__file__).read_text())
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    node = routes(functions["_read"], "GET", "/api/nodes/{}") | routes(functions["permitted"], "POST", "/api/nodes/{}")
    alone = {"GET /api/nodes/{}/plugins", "POST /api/nodes/{}/workspaces/kill-all"}  # not for one workspace
    channel = {f"POST /node/{ast.literal_eval(case.pattern.value)}" for item in ast.walk(functions["_channel"]) if isinstance(item, ast.Match)
               for case in item.cases if isinstance(case.pattern, ast.MatchValue)}
    code = node | {route.replace("/nodes/{}/", "/nodes/{}/workspaces/{}/", 1) for route in node - alone} | channel
    code |= routes(functions["_get"], "GET", "/api") | routes(functions["_post"], "POST")
    code |= {"POST /login", "POST /logout", "GET /login/options", "GET /login/start", "GET /login/callback", "GET /", "GET /login", "GET /{}", "GET /metrics"}  # not in a match statement
    code |= routes(next(node for node in ast.walk(ast.parse(Path(users.__file__).read_text())) if isinstance(node, ast.FunctionDef) and node.name == "answer"))
    assert len(node) == 24 and len(channel) == 3
    assert code == {f"{method.upper()} {re.sub(r'{\w+}', '{}', path)}" for path, item in document["paths"].items() for method in item}
