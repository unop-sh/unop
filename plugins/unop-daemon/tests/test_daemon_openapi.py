"""GET /api/openapi.json: it has each address of server.py, and the answers have the form that it says."""

import ast
import http.client
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_daemon import openapi, server
from unop_ui import users

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "echo"
# tools = ["note"]
# ///
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx):
    return dict(ctx.vars)
'''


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


def conforms(value: Any, schema: Any, schemas: Any, where: str = "") -> None:
    """The part of JSON Schema that the document uses."""
    if "$ref" in schema:
        return conforms(value, schemas[schema["$ref"].rsplit("/", 1)[1]], schemas, where)
    kinds = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool, "null": type(None)}
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        assert any(isinstance(value, kinds[item]) for item in types), f"{where}: {value!r} is not {types}"
    assert value in schema.get("enum", [value]), where
    for name in schema.get("required", []):
        assert name in value, f"{where}.{name} is absent"
    for name, item in (value if isinstance(value, dict) else {}).items():
        assert "properties" not in schema or name in schema["properties"], f"{where}.{name} is not in the document"
        conforms(item, schema.get("properties", {}).get(name, {}), schemas, f"{where}.{name}")
    for item in value if isinstance(value, list) else []:
        conforms(item, schema.get("items", {}), schemas, f"{where}[]")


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
    workspace = routes(functions["answer"])
    code = workspace | routes(functions["route"]) | {route.replace("/api/", "/api/workspaces/{}/", 1) for route in workspace}
    code |= {"GET /api/workspaces", "POST /api/workspaces/kill-all", "GET /api/ui", "GET /api/openapi.json", "GET /api/events", "GET /api/panels/{}/{}", "POST /api/panels/{}/{}", "GET /api/workspaces/{}/panels/{}/{}", "POST /api/workspaces/{}/panels/{}/{}",
             "GET /api/workspaces/{}/events", "POST /login", "POST /logout", "GET /login/options", "GET /login/start", "GET /login/callback", "POST /hooks/{}", "POST /hooks/{}/{}", "GET /", "GET /login", "GET /{}", "GET /metrics"}  # not in a match statement
    code |= routes(next(node for node in ast.walk(ast.parse(Path(users.__file__).read_text())) if isinstance(node, ast.FunctionDef) and node.name == "answer"))
    assert len(workspace) >= 18 and code == {f"{method.upper()} {re.sub(r'{\w+}', '{}', path)}" for path, item in document["paths"].items() for method in item}
    # an address in an if statement is not in a match statement: each such text must be in the document too
    texts = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"/(?:api|hooks|login)[\w./-]*", node.value)}
    known = {route.split(" ")[1] for route in code}
    assert texts and all(any(path == text or text.endswith("/") and path.startswith(text) for path in known) for text in texts)


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[Any]:
    config = tmp_path / "home/.config/unop"
    config.mkdir(parents=True)
    (config / "policy.toml").write_text('tools = ["note"]\n')
    (tmp_path / "work").mkdir()
    (tmp_path / "work/flow.py").write_text(FLOW)
    env = {"HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    process = subprocess.Popen([sys.executable, "-m", "unop_daemon.server", "--root", str(tmp_path / "work"), "--port", "0"], env=env, text=True, stderr=subprocess.PIPE)
    assert process.stderr
    port = int(process.stderr.readline().rsplit(":", 1)[1].split("/")[0])
    process.stderr.readline()

    def send(method: str, path: str, body: Any = None, auth: bool = True) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        token = (config / "daemon.token").read_text().strip()
        connection.request(method, path, None if body is None else json.dumps(body).encode(), {"Authorization": f"Bearer {token}"} if auth else {})
        reply = connection.getresponse()
        data = b"" if reply.headers["Content-Type"] == "text/event-stream" else reply.read()
        connection.close()
        return reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else None

    yield send
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=20)


def test_the_answers_have_the_form_of_the_document(daemon: Any) -> None:
    assert daemon("GET", "/api/openapi.json", auth=False)[0] == 401
    document = daemon("GET", "/api/openapi.json")[1]
    assert document["paths"] == openapi.build()["paths"]
    run = daemon("POST", "/api/runs", {"path": "flow.py", "vars": {"a": 1}})[1]["run_id"]
    end = time.monotonic() + 20
    while daemon("GET", f"/api/runs/{run}")[1]["state"] != "SUCCEEDED":
        assert time.monotonic() < end
        time.sleep(0.05)
    values = {"run_id": run, "workspace": "default", "topic": "workflow", "file": "index.html", "session_id": "absent", "username": "nobody", "approval_id": "absent", "hook": "absent", "panel": "absent", "call": "absent"}
    bodies = {"runs": {"path": "flow.py", "dry_run": True}, "fork": {"from": "work"}, "steer": {"message": "m"}, "sessions": {"label": "laptop"}, "approval_id": {"grant": True}}
    checked = 0
    # kill-all is the last one, because it blocks new runs
    for path, item in sorted(document["paths"].items(), key=lambda pair: "kill-all" in pair[0]):
        for method, operation in item.items():
            names = values | {"name": "config" if "schema" in path else "unop-connect"}
            url = re.sub(r"{(\w+)}", lambda match: names[match[1]], path) + ("?path=flow.py" if path.endswith("/plan") else "")
            body = bodies.get(path.rsplit("/", 1)[1].strip("{}"), {}) if method == "post" else None
            status, data = daemon(method.upper(), url, body)
            assert str(status) in operation["responses"], (method, path, status, data)
            assert data is None or data.get("error") != "no such address" if isinstance(data, dict) else True, path
            [(media, content)] = operation["responses"][str(status)]["content"].items()
            if media == "application/json":
                conforms(data, content["schema"], document["components"]["schemas"], f"{method} {path} {status}")
                checked += 1
    assert checked > 50
