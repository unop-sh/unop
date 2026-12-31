import asyncio
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import unop_events
from unop.plugins import discover
from unop_events import HttpSink, SendFailed

PAYLOAD: dict[str, Any] = {
    "run_id": "run-1", "workflow": "triage", "step": "create", "approval": "ap-1", "error": None, "at": 1.0, "call": "c",
    "request": {"connection": "api", "op": "POST", "target": "https://api.example.com/v1", "args": {"json": {"name": "private person"}},
                "secret_ref": None}}
TOKEN = "t0ken/with+signs"


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            api.seen.append((self.path, body, self.headers))
            self.send_response(api.script.pop(0) if api.script else 200)
            self.send_header("Location", "http://169.254.169.254/")
            self.end_headers()

    api: Any = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    api.seen, api.script, api.url = [], [], f"http://127.0.0.1:{api.server_port}"
    threading.Thread(target=api.serve_forever, daemon=True).start()
    monkeypatch.setattr(unop_events, "WAIT_S", 0.01)
    yield api
    api.shutdown()
    api.server_close()


def emit(server: Any, type_: str = "call.WAITING_APPROVAL", payload: Any = PAYLOAD, **settings: Any) -> None:
    sink = HttpSink(**{"url": f"{server.url}/hook", "allow_private_network": True} | settings)
    asyncio.run(sink.emit(7, type_, payload))


def test_json_has_the_action_and_no_arguments(server: Any) -> None:
    emit(server)
    [(path, body, headers)] = server.seen
    assert path == "/hook" and headers["Idempotency-Key"] == "run-1-7" and headers["Authorization"] is None
    assert body == {"event": "approval.requested", "seq": 7, "run_id": "run-1", "workflow": "triage", "step": "create",
                    "approval": "ap-1", "error": None, "at": 1.0, "action": "POST https://api.example.com/v1"}


def test_a_question_with_an_added_driver_does_not_offer_unop_approve(server: Any) -> None:
    question = PAYLOAD | {"request": {"connection": "ctx.approve", "op": "APPROVE", "target": "create", "args": {"reason": "Continue?", "driver": "fido2"}}}
    emit(server, payload=question)
    emit(server, payload=question, format="discord")
    assert server.seen[0][1]["driver"] == "fido2"
    assert "unop resume run-1" in server.seen[1][1]["content"] and "unop approve" not in server.seen[1][1]["content"]


def test_only_selected_events_are_sent(server: Any) -> None:
    for type_ in ("run.RUNNING", "call.APPLIED", "attempt.SUCCEEDED", "control.pause", "run.SUCCEEDED"):
        emit(server, type_)
    assert server.seen == []
    for type_ in ("attempt.FAILED_CLEAN", "attempt.FAILED_DIRTY", "run.FAILED", "control.kill"):
        emit(server, type_)
    emit(server, "run.SUCCEEDED", events=["run.*"])
    assert [body["event"] for _, body, _ in server.seen] == ["step.failed", "step.failed", "run.FAILED", "control.kill", "run.SUCCEEDED"]


def test_chat_formats_cannot_mention_people(server: Any) -> None:
    hostile = PAYLOAD | {"error": "<!channel> @everyone & more", "workflow": "x" * 5000}
    emit(server, "run.FAILED", hostile, format="slack")
    emit(server, "run.FAILED", hostile, format="discord")
    slack, discord = server.seen[0][1], server.seen[1][1]
    assert "&lt;!channel&gt; @everyone &amp; more" in slack["text"] and "<" not in slack["text"]
    assert discord["allowed_mentions"] == {"parse": []} and len(discord["content"]) <= 2000


def test_ntfy(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NTFY_TOKEN", TOKEN)
    emit(server, url=f"{server.url}/alerts", format="ntfy", secret_ref="env://NTFY_TOKEN")
    [(path, body, headers)] = server.seen
    assert path == "/" and body["topic"] == "alerts" and body["title"] == "Approval needed" and "unop approve ap-1" in body["message"]
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    with pytest.raises(SendFailed, match="topic"):
        emit(server, url=server.url, format="ntfy")


def test_secrets_are_not_in_the_message_or_the_error(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NTFY_TOKEN", TOKEN)
    monkeypatch.setenv("HOOK", f"{server.url}/services/T0/B0/s3cretpath")
    leak = PAYLOAD | {"error": f"failed with {TOKEN} at {server.url}/services/T0/B0/s3cretpath"}
    server.script = [200, 403]
    emit(server, "run.FAILED", leak, url="env://HOOK", secret_ref="env://NTFY_TOKEN")
    assert TOKEN not in json.dumps(server.seen[0][1]) and "s3cretpath" not in json.dumps(server.seen[0][1])
    with pytest.raises(SendFailed) as error:
        emit(server, "run.FAILED", leak, url="env://HOOK", secret_ref="env://NTFY_TOKEN")
    assert "status 403" in str(error.value) and "s3cretpath" not in str(error.value) and TOKEN not in str(error.value)


@pytest.mark.parametrize("script, requests, passes", [([503, 200], 2, True), ([429, 429], 2, False), ([400], 1, False), ([302, 302], 1, False)])
def test_attempts(server: Any, script: list[int], requests: int, passes: bool) -> None:
    server.script = script
    if passes:
        emit(server)
    else:
        with pytest.raises(SendFailed):
            emit(server)
    assert len(server.seen) == requests and {path for path, _, _ in server.seen} == {"/hook"}  # no redirect


def test_a_private_address_is_blocked(server: Any) -> None:
    with pytest.raises(SendFailed, match="non-public"):
        emit(server, allow_private_network=False)
    assert server.seen == []


def test_a_secret_is_not_sent_without_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NTFY_TOKEN", TOKEN)
    with pytest.raises(SendFailed, match="https"):
        asyncio.run(HttpSink(url="http://example.com/x", secret_ref="env://NTFY_TOKEN").emit(1, "run.FAILED", PAYLOAD))
    monkeypatch.setenv("HOOK", "http://example.com/services/T0/B0/x")  # the address itself is the secret
    with pytest.raises(SendFailed, match="https"):
        asyncio.run(HttpSink(url="env://HOOK").emit(1, "run.FAILED", PAYLOAD))


@pytest.mark.parametrize("settings", [{}, {"url": "ftp://x"}, {"url": "https://x", "format": "teams"}, {"url": "https://x", "events": "run.*"},
                                      {"url": "https://x", "secret_ref": "plain"}, {"url": "https://x", "other": 1}])
def test_wrong_settings(settings: dict[str, Any]) -> None:
    with pytest.raises((TypeError, ValueError)):
        HttpSink(**settings)


FLOW = '''# /// script
# dependencies = ["unop"]
# [tool.unop]
# name = "sample"
# events = ["http"]
# ///
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx):
    raise ValueError("broken")
'''


@pytest.mark.parametrize("script", [[], [500, 500]])
def test_cli_run(server: Any, tmp_path: Path, script: list[int]) -> None:
    """The kernel selects the plugin by its entry point. A dead endpoint does not change the run."""
    server.script = list(script)
    (tmp_path / "workflow.py").write_text(FLOW)
    policy = tmp_path / ".config/unop/policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text(f'[plugins.http]\nurl = "{server.url}/hook"\nallow_private_network = true\n')  # only the operator can permit this address
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    subprocess.run([sys.executable, "-c", "import pathlib\nfrom unop import manifest, policy\nm = manifest.load(pathlib.Path('workflow.py'))\n"
                    "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))"], cwd=tmp_path, env=env, check=True)
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "workflow.py", "--json"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    result = json.loads(done.stdout)
    assert result["state"] == "FAILED"
    if script:
        assert "did not accept the event: status 500" in done.stdout
    else:
        assert [body["event"] for _, body, _ in server.seen] == ["step.failed", "run.FAILED"]


def test_the_entry_points() -> None:
    assert discover()["events:http"].value == discover()["sink:http"].value == "unop_events:HttpSink"


def test_the_operator_can_permit_http_with_a_secret(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOOK_TOKEN", TOKEN)
    monkeypatch.setattr(HttpSink, "_loopback", staticmethod(lambda url: False))  # as a name in a container network
    with pytest.raises(SendFailed, match="allow_insecure_http"):
        emit(server, secret_ref="env://HOOK_TOKEN")
    assert server.seen == []
    emit(server, secret_ref="env://HOOK_TOKEN", allow_insecure_http=True)
    assert server.seen[0][2]["Authorization"] == f"Bearer {TOKEN}"
