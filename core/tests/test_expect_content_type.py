"""expect_content_type: a sleeping or signed-out system can answer 200 with an HTML page. That is no success."""

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from support import Sandbox

READ = '@wf.step("work")\nasync def work(ctx):\n    return (await ctx.request("api", "GET", "/v1/x")).body\n'
WRITE = READ.replace('"GET", "/v1/x"', '"POST", "/v1/x", irreversible=True')
JSON = 'expect_content_type = "application/json"\n'


class Server:
    type: str | None = "text/html; charset=utf-8"
    body = b"<html>The instance sleeps</html>"
    status = 200
    hits = 0


@pytest.fixture
def server(sandbox: Sandbox) -> Iterator[Server]:
    state = Server()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do_GET(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state.hits += 1
            self.send_response(state.status)
            if state.type:
                self.send_header("Content-Type", state.type)
            self.send_header("Content-Length", str(len(state.body)))
            self.end_headers()
            self.wfile.write(state.body)

        do_POST = do_GET

    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    sandbox.api.url = f"http://127.0.0.1:{http.server_port}"
    yield state
    http.shutdown()
    http.server_close()


def allow(box: Sandbox, extra: str = "") -> None:
    box.allow(post="allow")
    box.policy.write_text(box.policy.read_text() + extra)


@pytest.mark.parametrize("place", ["workflow", "operator"])
def test_a_page_is_no_answer_to_a_read(sandbox: Sandbox, server: Server, place: str) -> None:
    allow(sandbox, JSON if place == "operator" else "")
    sandbox.write(READ, extra=f"# {JSON}" if place == "workflow" else "")
    result = sandbox.run()
    assert result.code == 1 and result.json["state"] == "FAILED", result
    assert "expected application/json" in result.json["error"] and "text/html" in result.json["error"]


def test_the_effect_of_a_change_is_not_known(sandbox: Sandbox, server: Server) -> None:
    allow(sandbox)
    sandbox.write(WRITE, extra=f"# {JSON}")
    result = sandbox.run()
    assert result.json["state"] == "NEEDS_OPERATOR", result
    server.type, server.body = "Application/JSON;charset=UTF-8", b'{"id": 1}'  # the system is awake
    result = sandbox.cli("resume", result.json["run_id"], "--json")
    assert result.json["state"] == "SUCCEEDED" and result.json["output"] == {"id": 1} and server.hits == 2


@pytest.mark.parametrize("type, body, output", [("application/json", b'{"id": 1}', {"id": 1}), (None, b"", None), ("text/html", b"", None)])
def test_json_and_an_empty_answer_pass(sandbox: Sandbox, server: Server, type: str | None, body: bytes, output: Any) -> None:
    server.type, server.body = type, body  # a DELETE often gives 204 without a body and without a type
    allow(sandbox)
    sandbox.write(WRITE, extra=f"# {JSON}")
    result = sandbox.run()
    assert result.code == 0 and result.json["output"] == output, result


def test_a_missing_type_with_a_body_does_not_pass(sandbox: Sandbox, server: Server) -> None:
    server.type, server.body = None, b"{}"
    allow(sandbox)
    sandbox.write(READ, extra=f"# {JSON}")
    assert "no content type" in sandbox.run().json["error"]


def test_a_rejected_change_keeps_its_status(sandbox: Sandbox, server: Server) -> None:
    server.status = 403
    allow(sandbox)
    sandbox.write(WRITE, extra=f"# {JSON}")
    result = sandbox.run()
    assert result.json["state"] == "FAILED" and "status 403" in result.json["error"]


def test_without_the_key_nothing_changes(sandbox: Sandbox, server: Server) -> None:
    allow(sandbox)
    sandbox.write(WRITE)
    assert sandbox.run().json["output"] == server.body.decode()


def test_two_different_types_send_nothing(sandbox: Sandbox, server: Server) -> None:
    allow(sandbox, 'expect_content_type = "text/csv"\n')
    sandbox.write(WRITE, extra=f"# {JSON}")
    result = sandbox.run()
    assert "different expect_content_type" in result.json["error"] and not server.hits


@pytest.mark.parametrize("line", ['expect_content_type = "json"', 'expect_content_type = "application/json; charset=utf-8"',
                                  'expect_content_type = ""', 'type = "ssh"\n# expect_content_type = "application/json"'])
def test_a_wrong_setting_is_refused(sandbox: Sandbox, line: str) -> None:
    sandbox.write(READ, extra=f"# {line}\n", accept=False)
    result = sandbox.cli("check", "workflow.py")
    assert result.code == 1 and "expect_content_type" in result.err and "Traceback" not in result.err


def test_the_plan_shows_it(sandbox: Sandbox) -> None:
    allow(sandbox)
    sandbox.write(READ, extra=f"# {JSON}")
    assert "expects application/json" in sandbox.cli("check", "workflow.py").out
