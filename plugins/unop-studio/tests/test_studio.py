"""The studio as a program: its rights, its answers, and the page in a real browser."""

import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import sample  # noqa: E402
import unop_studio  # noqa: E402

HERE = Path(__file__).parent
ENV = dict(os.environ)  # the browser needs the usual HOME
PATH = "triage/workflow.py"
ANN, VERA = (f"{name}-0123456789-0123456789-0123456789" for name in ("ann", "vera"))


class Program:
    def __init__(self, root: Path, module: str, settings: str) -> None:
        self.home, self.work = root / "home", root / "work"
        config = self.home / ".config/unop"
        (config / "daemon.toml").write_text(settings)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), "ANN": ANN, "VERA": VERA}
        code = f"import sys; from {module} import main; sys.exit(main())"
        self.process = subprocess.Popen([sys.executable, "-c", code, "--root", str(self.work), "--port", "0"], env=self.env, text=True, stderr=subprocess.PIPE)
        assert self.process.stderr
        line = self.process.stderr.readline()
        assert "http" in line, line + self.process.stderr.read()
        self.name, self.port = line.split(":")[0], int(line.rsplit(":", 1)[1].split("/")[0])
        self.process.stderr.readline()
        self.token = (config / "daemon.token").read_text().strip()

    def send(self, method: str, path: str, body: Any = None, **headers: str) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        connection.request(method, path, None if body is None else json.dumps(body), {"Authorization": f"Bearer {self.token}"} | headers)
        reply = connection.getresponse()
        data = reply.read()
        connection.close()
        return reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else data.decode()


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Program]]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sample.make(tmp_path / "home", tmp_path / "work")
    sample.accept(tmp_path / "work" / PATH)
    made: list[Program] = []

    def make(module: str = "unop_studio", settings: str = "") -> Program:
        made.append(Program(tmp_path, module, settings))
        return made[-1]

    yield make
    for program in made:
        program.process.send_signal(signal.SIGTERM)
        program.process.wait(30)


GRAPH = f"/api/panels/studio/graph?path={PATH}"


def test_the_program_opens_the_studio_first_and_has_no_webhook(start: Callable[..., Program]) -> None:
    studio = start()
    assert studio.name == "unop-studio" and studio.send("GET", "/api/ui")[1] == {"first": "studio", "panels": [{"name": "studio", "title": "Studio", "actions": ["dry-run", "edit", "create", "approve"]}], "sign_out": False, "sessions": True}
    status, graph = studio.send("GET", GRAPH)
    assert status == 200 and len(graph["nodes"]) == 8
    assert graph["source"] == {name: (studio.work / "triage" / name).read_text() for name in ("workflow.py", "config.toml", "routes.toml", "hooks.toml")}
    change = {"kind": "step", "name": "read", "value": {"retries": 2}}
    status, answer = studio.send("POST", "/api/panels/studio/edit", {"path": PATH, "versions": graph["versions"], "change": change})
    assert status == 200 and "+@wf.step(\"read\", retries=2)  # keep me" in answer["diff"] and answer["graph"]["versions"] != graph["versions"]
    for path, body, code in (("edit", {"path": PATH, "versions": graph["versions"], "change": change | {"value": {"retries": 5}}}, 409), ("edit", {"path": PATH}, 400),
                             ("edit", {"path": "../x.py", "versions": {}, "change": change}, 404), ("graph", {}, 403), ("other", {}, 403)):
        assert studio.send("POST", f"/api/panels/studio/{path}", body)[0] == code, path
    for number in ("Infinity", "NaN", -1):
        assert studio.send("POST", "/api/panels/studio/edit", {"path": PATH, "versions": answer["graph"]["versions"], "change": change | {"value": {"backoff_s": float(number)}}})[0] == 400
    deep: Any = 1
    for _ in range(700):
        deep = [deep]
    assert studio.send("POST", "/api/panels/studio/edit", {"path": PATH, "versions": answer["graph"]["versions"], "change": {"kind": "vars", "name": "team", "value": deep}})[0] in (400, 409)
    assert studio.send("GET", GRAPH, Authorization="Bearer wrong")[0] == 401 and studio.send("GET", GRAPH, Host="evil.example")[0] == 421
    assert studio.send("POST", "/api/panels/studio/edit", {}, Origin="https://evil.example")[0] == 403
    assert studio.send("POST", "/hooks/any", {})[0] == 404 and studio.send("GET", "/api/panels/absent/graph")[0] == 404
    assert studio.send("GET", "/ui/plugins/studio/panel.js", Authorization="")[0] == 401
    document = studio.send("GET", "/api/openapi.json")[1]
    assert document["info"]["title"] == "unop-studio" and not any(path.startswith("/hooks/") for path in document["paths"])


def test_the_daemon_shows_it_only_if_the_operator_names_it(start: Callable[..., Program]) -> None:
    assert start("unop_daemon.server").send("GET", GRAPH)[0] == 404
    daemon = start("unop_daemon.server", '[ui.panels.studio]\ntitle = "Studio"\n')
    status, graph = daemon.send("GET", GRAPH)
    assert status == 200 and daemon.send("GET", "/api/ui")[1].keys() == {"panels", "sign_out", "sessions"}
    body = {"path": PATH, "versions": graph["versions"], "change": {"kind": "vars", "name": "team", "value": "x"}}
    assert daemon.send("POST", "/api/panels/studio/edit", body)[0] == 403  # actions has no "edit"
    assert "ops" in (daemon.work / PATH).read_text()


def test_the_page_in_a_browser(start: Callable[..., Program]) -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    home = Path(os.environ["HOME"]) / ".config/unop/ui"
    (home / "ui/plugins/studio").mkdir(parents=True)
    (home / "theme.css").write_text(":root { --accent: rgb(190, 160, 255); }\n")
    (home / "ui/plugins/studio/studio.css").write_text((unop_studio.panel() / "studio.css").read_text() + ".studio-bar { outline: 1px dotted; }\n")
    studio = start(settings='ui_dir = "ui"\n')
    result = subprocess.run([node, HERE / "page.mjs"], capture_output=True, text=True, timeout=180, env=ENV | {
        "UNOP_URL": f"http://127.0.0.1:{studio.port}", "UNOP_TOKEN": studio.token, "UNOP_WORK": str(studio.work)})
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stderr
    print(result.stdout)


def test_the_studio_has_the_switches_of_the_daemon(start: Callable[..., Program]) -> None:
    studio = start(settings='[users.ann]\ntoken_ref = "env://ANN"\nrole = "admin"\n[users.vera]\ntoken_ref = "env://VERA"\nrole = "viewer"\n')
    ann, vera = ({"Authorization": f"Bearer {token}"} for token in (ANN, VERA))
    assert studio.send("GET", f"/api/plugins?path={PATH}", **vera)[1]["workflow"] == "triage"
    body = {"path": PATH, "scope": "workspace", "plugin": "connection:ssh", "enabled": False}
    assert studio.send("POST", "/api/plugins/toggle", body, **vera)[0] == 403
    before = (studio.work / "triage/config.toml").read_text()
    status, done = studio.send("POST", "/api/plugins/toggle", body, **ann)
    assert status == 200 and done["changed"] and done["problems"] == []
    row = next(row for row in studio.send("GET", f"/api/plugins?path={PATH}", **vera)[1]["plugins"] if row["id"] == "connection:ssh")
    assert row["disabled_by"] == "workspace" and studio.send("GET", GRAPH, **vera)[1]["problems"] == []
    assert studio.send("POST", "/api/plugins/toggle", body | {"enabled": True}, **ann)[0] == 200 and (studio.work / "triage/config.toml").read_text() == before
    assert "/api/plugins/toggle" in studio.send("GET", "/api/openapi.json", **vera)[1]["paths"]
