"""A real OPA server with a real Rego rule, the real unop command, and unop-gates. Only the payment server is a mock.

UNOP_OPA is the command of the program opa, for example: docker run --rm --network host openpolicyagent/opa. Default: opa in the PATH.
"""

import http.client
import json
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("unop_gates")
OPA = shlex.split(os.environ.get("UNOP_OPA", "")) or [path] if (path := shutil.which("opa")) or os.environ.get("UNOP_OPA") else []
pytestmark = pytest.mark.skipif(not OPA, reason="the program opa is not installed. UNOP_OPA can be its command")
RULE = '''package unop
import rego.v1

payment := input.request.args.json

default decision := "ask"
decision := "deny" if payment.amount > 1000
decision := "deny" if payment.risk == "high"
decision := "allow" if { input.request.op == "POST"; payment.amount <= 100; payment.risk == "low" }
'''
FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "pay"
# vars = { amount = 90, risk = "low" }
# [tool.unop.connections.payments]
# base_url = "URL"
# methods = ["POST"]
# paths = ["/pay"]
# ///
from unop import Workflow
wf = Workflow()
@wf.step("pay")
async def pay(ctx):
    await ctx.request("payments", "POST", "/pay", irreversible=True, json={"amount": int(ctx.vars["amount"]) if ctx.vars["risk"] != "text" else ctx.vars["amount"], "risk": ctx.vars["risk"]})
    return "paid"
if __name__ == "__main__":
    wf.cli()
'''


class Opa:
    def __init__(self) -> None:
        with closing(socket.socket()) as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.process: subprocess.Popen[bytes] | None = None

    def call(self, method: str, path: str, body: str = "") -> int:
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as connection:
            connection.request(method, path, body.encode())
            return connection.getresponse().status

    def start(self) -> None:
        self.process = subprocess.Popen([*OPA, "run", "--server", "--addr", f"127.0.0.1:{self.port}", "--log-level", "error"])
        end = time.monotonic() + 60
        while True:
            try:
                assert self.call("PUT", "/v1/policies/unop", RULE) == 200
                return
            except OSError:
                assert time.monotonic() < end and self.process.poll() is None, "OPA did not start"
                time.sleep(0.1)

    def stop(self) -> None:
        if self.process:
            self.process.terminate()
            self.process.wait(30)
            self.process = None


@pytest.fixture(scope="module")
def server() -> Iterator[Opa]:
    opa = Opa()
    yield opa
    opa.stop()


class Lab:
    def __init__(self, tmp: Path, opa: Opa) -> None:
        self.opa, self.work, self.config, self.paid = opa, tmp / "work", tmp / "home/.config/unop", list[Any]()
        self.work.mkdir()
        self.config.mkdir(parents=True)
        self.env = {"HOME": str(tmp / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
        paid = self.paid

        class Payments(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                paid.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_: object) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Payments)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        (self.work / "pay.py").write_text(FLOW.replace("URL", self.url))

    def gate(self, table: str) -> None:
        (self.config / "policy.toml").write_text(f'approval = "compose"\n[plugins.compose]\n{table}\ntrust_as = true\n[plugins.opa]\nurl = "http://127.0.0.1:{self.opa.port}/v1/data/unop/decision"\n'
            f'[connections.payments]\nbase_url = "{self.url}"\nmethods = ["POST"]\npaths = ["/pay"]\nallow_private_network = true\nallow_insecure_http = true\n')

    def unop(self, *args: str) -> tuple[int, str]:
        done = subprocess.run([sys.executable, "-m", "unop.cli", *args], env=self.env, cwd=self.work, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout + done.stderr

    def rows(self, query: str) -> list[Any]:
        with closing(sqlite3.connect(self.work / ".runtime/journal.db")) as journal:
            return journal.execute(query).fetchall()

    def approval(self) -> tuple[str, str, str | None]:
        """The newest run, its approval, and the actor."""
        return self.rows("SELECT a.run_id, p.approval_id, p.actor FROM approvals p JOIN tool_calls USING (call_id) JOIN step_attempts a USING (attempt_id) ORDER BY p.rowid DESC LIMIT 1")[0]  # type: ignore[no-any-return]


@pytest.fixture
def lab(tmp_path: Path, server: Opa) -> Iterator[Lab]:
    if server.process is None:
        server.start()
    lab = Lab(tmp_path, server)
    yield lab
    lab.http.shutdown()
    lab.http.server_close()


@pytest.mark.parametrize(("amount", "risk", "code"), [(90, "low", 0), (100, "low", 0), (101, "low", 75), (1001, "low", 1), (90, "high", 1),
                                                    (90, "text", 1)])  # Rego: each text is more than each number, thus "90" is denied
def test_the_rule_decides_by_amount_and_risk(lab: Lab, amount: int, risk: str, code: int) -> None:
    lab.gate('all = ["opa"]')
    found, text = lab.unop("run", "pay.py", "--json", "--var", f"amount={amount}", "--var", f"risk={risk}")
    assert found == code, text
    assert lab.paid == ([{"amount": amount, "risk": risk}] if code == 0 else [])
    assert (lab.approval()[2] or "") == {0: "compose (all: opa)", 1: "compose (all denied: opa)", 75: ""}[code]


def test_without_opa_nothing_is_paid_until_it_answers(lab: Lab) -> None:
    lab.gate('all = ["opa"]')
    lab.opa.stop()
    code, text = lab.unop("run", "pay.py", "--json")
    assert code == 75 and "OPA gave no answer" in text, text
    run, approval, _ = lab.approval()
    assert lab.unop("resume", run)[0] == 75
    code, text = lab.unop("approve", approval)
    assert code != 0 and "not an open gate" in text, text  # no person can replace OPA
    assert lab.paid == [] and lab.approval()[2] is None
    lab.opa.start()
    assert lab.unop("resume", run)[0] == 0 and len(lab.paid) == 1 and lab.unop("verify-log", run)[0] == 0


def test_opa_is_one_vote_also_after_a_resume(lab: Lab) -> None:
    lab.gate('quorum = { required = 2, drivers = ["opa", "terminal", "terminal"] }')
    assert lab.unop("run", "pay.py")[0] == 75
    run, approval, _ = lab.approval()
    for _ in range(2):
        code, text = lab.unop("resume", run)
        assert code == 75 and "1 of 2 distinct principals approved: opa" in text, text
    assert lab.paid == []
    assert lab.unop("approve", approval, "--as", "alice")[0] == 0 and lab.unop("resume", run)[0] == 0
    assert len(lab.paid) == 1 and str(lab.approval()[2]).startswith("compose (quorum 2/3: opa, terminal (alice (uid:")


def test_one_person_is_one_vote_while_opa_is_stopped(lab: Lab) -> None:
    lab.gate('quorum = { required = 2, drivers = ["opa", "terminal", "terminal"] }')
    lab.opa.stop()
    assert lab.unop("run", "pay.py")[0] == 75
    run, approval, _ = lab.approval()
    assert lab.unop("approve", approval, "--as", "alice")[0] == 0
    code, text = lab.unop("approve", approval, "--as", "alice")
    assert code != 0 and "waits for a different person" in text, text
    assert lab.unop("resume", run)[0] == 75 and lab.paid == []


def test_opa_denies_after_a_person_approved(lab: Lab) -> None:
    lab.gate('all = ["opa", "terminal"]')
    lab.opa.stop()
    assert lab.unop("run", "pay.py", "--var", "amount=5000")[0] == 75
    run, approval, _ = lab.approval()
    assert lab.unop("approve", approval, "--as", "alice")[0] == 0
    lab.opa.start()
    assert lab.unop("resume", run)[0] == 1 and lab.paid == [] and "denied" in str(lab.approval()[2])
