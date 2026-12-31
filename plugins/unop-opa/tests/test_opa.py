import asyncio
import io
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
import unop_opa
from unop.contracts import Action, Request
from unop_opa import OpaDriver

ACTION = Action("d", "run-1", "write", Request("api", "POST", "https://a.example.com/v1/x", {"json": {"n": 1}}, "env://KEY"), "undo", 1)


class Server:
    def __init__(self) -> None:
        self.reply: Any = {}
        self.status, self.seen = 200, []  # type: tuple[int, list[Any]]
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def do_POST(self) -> None:
                outer.seen.append((self.path, self.headers["Authorization"], json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                data = json.dumps(outer.reply).encode()
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1/data/unop/decision"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def server() -> Iterator[Server]:
    server = Server()
    yield server
    server.http.shutdown()
    server.http.server_close()


@pytest.mark.parametrize(("reply", "answer"), [
    ({"result": "allow"}, True), ({"result": True}, True), ({"result": "deny"}, False), ({"result": False}, False), ({"result": "ask"}, None), ({}, None),
    ({"result": 1}, None), ({"result": "yes"}, None), ({"result": {"allow": True}}, None), ([], None)])
def test_answers(server: Server, reply: Any, answer: bool | None) -> None:
    server.reply = reply
    assert asyncio.run(OpaDriver(url=server.url).ask(ACTION)) is answer
    path, _, body = server.seen[0]
    assert path == "/v1/data/unop/decision" and body["input"]["request"]["target"] == ACTION.request.target and body["input"]["step_id"] == "write"


def test_an_error_asks_a_person(server: Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("OPA_TOKEN", "a-secret-token")
    server.status, server.reply = 500, "a-secret-token"
    assert asyncio.run(OpaDriver(url=server.url, token_env="OPA_TOKEN").ask(ACTION)) is None
    assert server.seen[0][1] == "Bearer a-secret-token" and "a-secret-token" not in capsys.readouterr().err
    assert asyncio.run(OpaDriver(url="http://127.0.0.1:9/v1/data/x").ask(ACTION)) is None


def test_without_a_decision_a_person_in_the_terminal_decides(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    async def yes(self: Any, action: Action) -> bool:
        return True

    monkeypatch.setattr("unop_opa.CliApprovalDriver.ask", yes)
    for reply, answer in (({"result": "ask"}, True), ({}, True), ({"result": 1}, True), ({"result": "deny"}, False)):
        server.reply = reply
        assert asyncio.run(OpaDriver(url=server.url).ask(ACTION)) is answer


def test_wrong_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for options, words in (({}, "address of a rule"), ({"url": "http://127.0.0.1/other"}, "address"), ({"url": "http://opa.internal/v1/data/x"}, "https"),
                           ({"url": "https://a/v1/data/x", "token_env": "ABSENT"}, "ABSENT is not set")):
        with pytest.raises(ValueError, match=words):
            OpaDriver(**options)  # type: ignore[arg-type]
    OpaDriver(url="http://opa.internal/v1/data/x", allow_insecure_http=True)


def test_the_hook_refuses_only_a_deny(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    from unop import policy
    monkeypatch.setattr(policy, "load_operator_layers", lambda paths: [])
    monkeypatch.setattr(policy, "plugin_table", lambda layers, name: {"url": server.url})
    for reply, code in (({"result": "allow"}, 0), ({}, 0), ({"result": "deny"}, 2), ({"result": 7}, 1)):
        server.reply = reply
        monkeypatch.setattr("sys.stdin", io.StringIO('{"target": "GET https://a"}'))
        assert unop_opa.main() == code
