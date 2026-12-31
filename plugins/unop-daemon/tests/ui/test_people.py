"""Four persons and one administrator in a real browser, with the real daemon, unop-access, unop-gates, and unop-studio. Only the payment server is a mock."""

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("unop_access")
pytest.importorskip("unop_gates")
pytest.importorskip("unop_studio")
HERE = Path(__file__).parent
ROLES = {"requester": "operator", "alice": "approver", "bob": "approver", "viewer": "viewer"}
POLICY = '''approval = "compose"
[plugins.compose]
quorum = {{ required = 2, drivers = ["terminal", "terminal", "terminal"] }}
trust_as = true
[connections.payments]
base_url = "{url}"
methods = ["GET", "POST"]
paths = ["/v1/payments/*"]
secret_ref = "env://PAYMENTS_TOKEN"
allow_private_network = true
allow_insecure_http = true
'''


@pytest.fixture
def payments() -> Iterator[ThreadingHTTPServer]:
    """GET gives an open payment. GET /sent gives each POST."""
    sent: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, value: object) -> None:
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._reply({"id": "pay-1001", "amount": 250, "state": "open"})

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            sent.append(self.path)
            self._reply({"state": "released"})

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.sent = sent  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_a_payment_needs_two_persons(tmp_path: Path, payments: ThreadingHTTPServer) -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    home, work, url = tmp_path / "home", tmp_path / "work", f"http://127.0.0.1:{payments.server_port}"
    config = home / ".config/unop"
    config.mkdir(parents=True)
    work.mkdir()
    (config / "policy.toml").write_text(POLICY.format(url=url))
    (config / "daemon.toml").write_text('[ui.panels.studio]\ntitle = "Studio"\nactions = ["dry-run", "edit", "create", "approve"]\n' + "".join(
        f'[users.{name}]\ntoken_ref = "env://{name.upper()}_TOKEN"\nrole = "{role}"\n' for name, role in ROLES.items()))
    tokens = {f"{name.upper()}_TOKEN": f"{name}-0123456789-0123456789-0123456789" for name in ROLES}
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), "PAYMENTS_TOKEN": "payments-token-0123456789", **tokens}
    with subprocess.Popen([sys.executable, "-m", "unop_daemon.server", "--root", str(work), "--port", "0"], env=env, cwd=home, text=True, stderr=subprocess.PIPE) as daemon:
        try:
            assert daemon.stderr
            line = daemon.stderr.readline()
            assert "http://127.0.0.1:" in line, line + daemon.stderr.read()
            threading.Thread(target=daemon.stderr.read, daemon=True).start()  # a full pipe would stop the server
            result = subprocess.run([node, HERE / "people.mjs"], capture_output=True, text=True, timeout=240, env=os.environ | tokens | {
                "UNOP_URL": line.split()[1].removesuffix("/login"), "ADMIN_TOKEN": (config / "daemon.token").read_text().strip(), "UNOP_WORK": str(work), "PAYMENTS": url})
        finally:
            daemon.terminate()
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
    assert payments.sent == ["/v1/payments/pay-1001/release"], "the payment was released one time"  # type: ignore[attr-defined]
