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
from unop.plugins import discover
from unop_vault import VaultSecrets

TOKEN = "hvs.t0ken-that-must-not-leak"
VALUE = "v4ult/secret+value=="
REF = "vault://secret/data/team/tickets#token"


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A mock of Vault, and of the ticket API that needs the secret."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do_GET(self) -> None:
            auth = self.headers["Authorization"]
            api.seen.append((self.path, auth))
            if self.path.startswith("/v1/"):
                status, body = api.reply if auth == f"Bearer {TOKEN}" else (403, {"errors": ["permission denied"]})
            else:
                status, body = 200, {"echo": auth}
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Location", "/v1/other")
            self.end_headers()
            self.wfile.write(raw)

    api: Any = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    api.seen, api.url = [], f"http://127.0.0.1:{api.server_port}"
    api.reply = 200, {"data": {"data": {"token": VALUE, "port": 5, "empty": ""}, "metadata": {"version": 2}}}
    threading.Thread(target=api.serve_forever, daemon=True).start()
    monkeypatch.setenv("VAULT_ADDR", api.url + "/")
    monkeypatch.setenv("VAULT_TOKEN", TOKEN)
    yield api
    api.shutdown()
    api.server_close()


def resolve(ref: str = REF, private: bool = True) -> str:
    return VaultSecrets(allow_private_network=private).resolve(ref, origin="https://x:443")


def test_read(vault: Any) -> None:
    assert resolve() == VALUE and vault.seen == [("/v1/secret/data/team/tickets", f"Bearer {TOKEN}")]
    assert resolve("vault://ns1/secret/data/a#token") == VALUE and vault.seen[1][0] == "/v1/ns1/secret/data/a"

    async def in_a_loop() -> str:
        return resolve()

    assert asyncio.run(in_a_loop()) == VALUE  # the kernel calls it in its event loop


@pytest.mark.parametrize("ref", [
    "vault://secret/team#token", "vault://secret/data/a", "vault://secret/data/#x", "vault:///data/a#x", "vault://secret/data/../sys/x#y",
    "vault://secret/data/a?version=1#x", "vault://secret/data/a%2f..#x", "vault://secret/data/a//b#x", "vault://secret/data/a\n#x",
    "env://A", "vault://secret/data/a#x#y", "vault://u:p@host/data/a#x"])
def test_a_wrong_reference_sends_nothing(vault: Any, ref: str) -> None:
    with pytest.raises(LookupError):
        resolve(ref)
    assert vault.seen == []


@pytest.mark.parametrize("reply, message", [
    ((404, {"errors": [], "data": None}), "status 404"), ((403, {"errors": [f"denied {TOKEN}"]}), "status 403"),
    ((302, {}), "status 302"), ((500, f"trace {VALUE}".encode()), "status 500"), ((200, b"<html>"), "no text"), ((200, b"[" * 200_000), "no text"), ((200, {"data": []}), "no text"),
    ((200, {"data": {"data": None}}), "no text"), ((200, {"data": {"data": {"other": VALUE}}}), "no text")])
def test_errors_have_no_secret(vault: Any, reply: Any, message: str) -> None:
    vault.reply = reply
    with pytest.raises(LookupError, match=message) as error:
        resolve()
    assert TOKEN not in str(error.value) and VALUE not in str(error.value) and len(vault.seen) == 1  # no redirect


@pytest.mark.parametrize("field", ["port", "empty", "absent"])
def test_only_a_text_is_a_secret(vault: Any, field: str) -> None:
    with pytest.raises(LookupError, match="no text"):
        resolve(f"vault://secret/data/a#{field}")


def test_network_rules(vault: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(LookupError, match="allow_private_network"):
        resolve(private=False)
    monkeypatch.setenv("VAULT_ADDR", "http://vault.example.com:8200")
    with pytest.raises(LookupError, match="https"):
        resolve()
    monkeypatch.setenv("VAULT_ADDR", "http://127.0.0.1:1")
    with pytest.raises(LookupError, match="no connection"):
        resolve()
    monkeypatch.delenv("VAULT_TOKEN")
    with pytest.raises(LookupError, match="must be set"):
        resolve()
    assert vault.seen == []


RULE = '''[connections.api]
base_url = "{url}"
methods = ["GET"]
paths = ["/tickets"]
secret_ref = "{ref}"
'''
FLOW = '''# /// script
# dependencies = ["unop"]
# [tool.unop]
# name = "sample"
{rule}# ///
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx):
    return (await ctx.request("api", "GET", "/tickets")).body
'''


def run(tmp_path: Path, vault: Any, token: str) -> tuple[Any, str]:
    rule = RULE.format(url=vault.url, ref=REF)
    commented = "".join(f"# {line}\n" for line in rule.replace("[connections", "[tool.unop.connections").splitlines())
    (tmp_path / "workflow.py").write_text(FLOW.format(rule=commented))
    policy = tmp_path / ".config/unop/policy.toml"
    policy.parent.mkdir(parents=True)
    policy.write_text(rule + "allow_private_network = true\n[plugins.vault]\nallow_private_network = true\n")
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
           "VAULT_ADDR": vault.url, "VAULT_TOKEN": token}
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "workflow.py", "--json"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    return json.loads(done.stdout), done.stdout + done.stderr


def test_cli_run_keeps_the_value_out_of_the_journal(vault: Any, tmp_path: Path) -> None:
    result, output = run(tmp_path, vault, TOKEN)
    assert result["output"] == {"echo": "Bearer [REDACTED]"}, output
    assert ("/tickets", f"Bearer {VALUE}") in vault.seen
    files = b"".join(file.read_bytes() for file in (tmp_path / ".runtime").rglob("*") if file.is_file())
    assert not any(secret.encode() in files or secret in output for secret in (VALUE, TOKEN))


def test_cli_run_with_a_refused_token(vault: Any, tmp_path: Path) -> None:
    result, output = run(tmp_path, vault, "wrong-t0ken-value")
    assert result["state"] == "FAILED" and "status 403" in output and "wrong-t0ken-value" not in output
    assert not any(path == "/tickets" for path, _ in vault.seen)


def test_the_entry_point() -> None:
    assert discover()["secret:vault"].value == "unop_vault:VaultSecrets"


def test_the_operator_can_permit_http(vault: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_ADDR", vault.url.replace("127.0.0.1", "127.0.0.2"))  # not a name of this computer for the check
    with pytest.raises(LookupError, match="allow_insecure_http"):
        VaultSecrets(allow_private_network=True).resolve(REF, origin="https://x:443")
    with pytest.raises(LookupError) as error:  # the address check stays: no private network without its own permission
        VaultSecrets(allow_insecure_http=True).resolve(REF, origin="https://x:443")
    assert "allow_insecure_http" not in str(error.value) and vault.seen == []


@pytest.mark.parametrize(("name", "value"), [
    ("VAULT_TOKEN", TOKEN + "\n"), ("VAULT_TOKEN", TOKEN + "\r\nX: y"), ("VAULT_TOKEN", TOKEN + "\u00e4"), ("VAULT_ADDR", "http://127.0.0.1:1?x=1"),
    ("VAULT_ADDR", "http://127.0.0.1:1#x"), ("VAULT_ADDR", "https://h:x")])
def test_a_wrong_environment_sends_nothing_and_shows_no_token(vault: Any, monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(LookupError, match=name) as error:
        resolve()
    assert vault.seen == [] and TOKEN not in str(error.value)
