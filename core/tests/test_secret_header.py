"""secret_header: many products do not use Authorization."""

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from support import SECRET, Sandbox

WORK = '@wf.step("work")\nasync def work(ctx):\n    return (await ctx.request("api", "GET", "/v1/x")).body\n'


@pytest.fixture
def seen(sandbox: Sandbox) -> Iterator[list[dict[str, str]]]:
    """A server that returns the secret header in its body. The journal must not keep it."""
    found: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do_GET(self) -> None:
            found.append(dict(self.headers))
            body = b'{"echo": "%s"}' % self.headers.get("X-Api-Key", "").encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sandbox.api.url = f"http://127.0.0.1:{server.server_port}"
    yield found
    server.shutdown()
    server.server_close()


def policy(box: Sandbox, header: str = "") -> None:
    box.allow()
    box.policy.write_text(box.policy.read_text() + (f'secret_header = "{header}"\n' if header else ""))


def test_the_secret_goes_in_the_named_header(sandbox: Sandbox, seen: list[dict[str, str]]) -> None:
    policy(sandbox, "x-api-key")  # a header name has no case
    sandbox.write(WORK, extra='# secret_header = "X-Api-Key"\n')
    result = sandbox.run()
    assert result.json["output"] == {"echo": "[REDACTED]"}, result
    assert seen[0].get("X-Api-Key", seen[0].get("x-api-key")) == SECRET and "Authorization" not in seen[0]
    assert "env://UNOP_TEST_TOKEN in X-Api-Key" in sandbox.cli("check", "workflow.py").out


@pytest.mark.parametrize("operator, author", [("X-Api-Key", ""), ("", "X-Api-Key"), ("X-Api-Key", "X-Other")])
def test_an_author_cannot_move_the_secret(sandbox: Sandbox, seen: list[dict[str, str]], operator: str, author: str) -> None:
    policy(sandbox, operator)
    sandbox.write(WORK, extra=f'# secret_header = "{author}"\n' if author else "")
    result = sandbox.run()
    assert result.code == 1 and "different secret_header" in result.json["error"] and not seen


@pytest.mark.parametrize("name", ["Host", "content-length", "Idempotency-Key", "X Key", "X-Key\\r\\nHost", ""])
def test_reserved_and_wrong_names_are_refused(sandbox: Sandbox, name: str) -> None:
    sandbox.write(WORK, extra=f'# secret_header = "{name}"\n', accept=False)
    result = sandbox.cli("check", "workflow.py")
    assert result.code == 1 and "secret_header" in result.err and "Traceback" not in result.err
