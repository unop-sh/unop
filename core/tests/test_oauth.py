"""oauth://: PKCE login on a loopback address, private storage, renewal under a lock, origin binding, and redaction."""

import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import urlopen

import pytest
from support import Sandbox
from unop.defaults import oauth

ORIGIN = "https://api.example.com:443"


class Provider:
    """An authorization server. It checks PKCE, accepts a code and a refresh token one time only, and rotates the refresh token."""

    def __init__(self) -> None:
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh: set[str] = set()
        self.issued: list[str] = []
        self.requests: list[tuple[str, dict[str, str], str | None]] = []
        self.life: int | None = 3600
        self.reply: tuple[int, dict[str, Any]] | None = None
        self.lock = threading.Lock()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def do_POST(self) -> None:
                form = dict(parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                with provider.lock:
                    provider.requests.append((self.path, form, self.headers["Authorization"]))
                    status, body = provider.reply or ((200, {}) if self.path == "/revoke" else provider.token(form))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def authorize(self, url: str) -> dict[str, str]:
        """The person says yes. Return the query of the callback."""
        query = dict(parse_qsl(urlsplit(url).query))
        code = f"code/{len(self.codes)}"
        self.codes[code] = query
        return {"code": code, "state": query["state"]}

    def token(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if form["grant_type"] == "authorization_code":
            asked = self.codes.pop(form["code"], None)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).decode().rstrip("=")
            if not asked or asked["code_challenge_method"] != "S256" or asked["code_challenge"] != challenge or asked["redirect_uri"] != form["redirect_uri"]:
                return 400, {"error": "invalid_grant"}
        elif form["refresh_token"] not in self.refresh:
            return 400, {"error": "invalid_grant", "error_description": form["refresh_token"]}
        else:
            self.refresh.remove(form["refresh_token"])
        number = len(self.issued)
        self.issued.append(f"access+token/{number}")
        self.refresh.add(f"refresh+token/{number}")
        return 200, {"access_token": self.issued[-1], "refresh_token": f"refresh+token/{number}", "token_type": "Bearer", "scope": "read",
                     **({"expires_in": self.life} if self.life is not None else {})}


@pytest.fixture
def provider() -> Iterator[Provider]:
    found = Provider()
    yield found
    found.server.shutdown()
    found.server.server_close()


def settings(provider: Provider, **more: Any) -> dict[str, Any]:
    return {"auth_url": f"{provider.url}/authorize?audience=a", "token_url": f"{provider.url}/token", "client_id": "client-1", "scope": "read"} | more


def login(provider: Provider, change: dict[str, str] = {}, **more: Any) -> oauth.Record:
    """A browser follows the redirect of the provider."""
    def show(url: str) -> None:
        query = provider.authorize(url) | change
        target = dict(parse_qsl(urlsplit(url).query))["redirect_uri"]
        threading.Thread(target=lambda: urlopen(f"{target}?{urlencode(query)}").read(), daemon=True).start()

    return oauth.login("work", settings(provider, **more), show, wait_s=10)


def file(home: Path) -> Path:
    return home / ".config/unop/oauth/work.json"


def expire(home: Path) -> None:
    file(home).write_text(json.dumps(json.loads(file(home).read_text()) | {"expires_at": time.time() + 5}))


def test_login_uses_pkce_and_stores_a_private_file(home: Path, provider: Provider) -> None:
    urls: list[str] = []
    real = provider.authorize
    provider.authorize = lambda url: urls.append(url) or real(url)  # type: ignore[method-assign, func-returns-value]
    login(provider)
    asked = dict(parse_qsl(urlsplit(urls[0]).query))
    assert asked["audience"] == "a" and asked["code_challenge_method"] == "S256" and len(asked["code_challenge"]) == 43
    form = provider.requests[0][1]
    assert 43 <= len(form["code_verifier"]) <= 128 and form["code_verifier"] not in urls[0]
    assert urlsplit(asked["redirect_uri"]).hostname == "127.0.0.1" and len(asked["state"]) >= 32
    if sys.platform != "win32":
        assert stat.S_IMODE(file(home).stat().st_mode) == 0o600 and stat.S_IMODE(file(home).parent.stat().st_mode) == 0o700
    assert oauth.resolve("work", origin=ORIGIN) == "access+token/0" and len(provider.requests) == 1
    assert not list(file(home).parent.glob("*.part"))


def test_a_wrong_verifier_gives_no_token(home: Path, provider: Provider) -> None:
    code = provider.authorize(f"{provider.url}/a?" + urlencode({"state": "s", "code_challenge": "x" * 43, "code_challenge_method": "S256", "redirect_uri": "r"}))["code"]
    with pytest.raises(oauth.OAuthError, match="invalid_grant"):
        oauth._token(settings(provider), {"grant_type": "authorization_code", "code": code, "redirect_uri": "r", "code_verifier": "wrong"})


def test_a_forged_callback_changes_nothing(home: Path, provider: Provider) -> None:
    seen: list[int] = []

    def show(url: str) -> None:
        good = provider.authorize(url)
        target = dict(parse_qsl(urlsplit(url).query))["redirect_uri"]

        def browser() -> None:
            for query in ({"code": "evil", "state": "wrong"}, {"error": "access_denied"}, good):
                try:
                    seen.append(urlopen(f"{target}?{urlencode(query)}").status)
                except HTTPError as error:
                    seen.append(error.code)

        threading.Thread(target=browser, daemon=True).start()

    oauth.login("work", settings(provider), show, wait_s=10)
    assert [form["code"] for _, form, _ in provider.requests] == ["code/0"] and seen[:2] == [400, 400]


def test_a_refused_login_and_no_callback_write_no_file(home: Path, provider: Provider) -> None:
    with pytest.raises(oauth.OAuthError, match="access_denied"):
        login(provider, {"code": "", "error": "access_denied"})
    with pytest.raises(oauth.OAuthError, match="in time"):
        oauth.login("work", settings(provider), lambda url: None, wait_s=0.1)
    assert not file(home).exists()


@pytest.mark.parametrize("auth", ["post", "basic"])
def test_the_client_secret_is_a_reference(home: Path, provider: Provider, monkeypatch: pytest.MonkeyPatch, auth: str) -> None:
    monkeypatch.setenv("CLIENT_SECRET", "client/secret")
    login(provider, client_secret_ref="env://CLIENT_SECRET", client_auth=auth)
    _, form, header = provider.requests[0]
    if auth == "post":
        assert form["client_secret"] == "client/secret" and header is None
    else:
        assert "client_secret" not in form and header == "Basic " + base64.b64encode(b"client-1:client%2Fsecret").decode()
    assert "client/secret" not in file(home).read_text()
    with pytest.raises(oauth.OAuthError, match="Do not give the value"):
        login(provider, client_secret_ref="client/secret")


def test_one_process_renews_the_token_and_the_others_use_it(home: Path, provider: Provider) -> None:
    login(provider)
    expire(home)
    code = f"from unop.defaults import oauth; print(oauth.resolve('work', origin={ORIGIN!r}))"

    def child(_: int) -> str:
        return subprocess.run([sys.executable, "-c", code], env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)}, capture_output=True, text=True, check=True).stdout.strip()

    with ThreadPoolExecutor(6) as pool:
        assert set(pool.map(child, range(6))) == {"access+token/1"}
    assert [form["grant_type"] for _, form, _ in provider.requests] == ["authorization_code", "refresh_token"]
    record = json.loads(file(home).read_text())
    assert record["refresh_token"] == "refresh+token/1" and record["client_id"] == "client-1"
    if sys.platform != "win32":
        assert stat.S_IMODE(file(home).stat().st_mode) == 0o600


def test_a_failed_renewal_keeps_the_file_and_shows_no_token(home: Path, provider: Provider) -> None:
    login(provider)
    expire(home)
    before = file(home).read_text()
    provider.reply = 503, {"error": "refresh+token/0 is <bad>"}
    with pytest.raises(oauth.OAuthError, match="status 503") as error:
        oauth.resolve("work", origin=ORIGIN)
    assert file(home).read_text() == before and "refresh+token" not in str(error.value)
    provider.reply = None
    provider.refresh.clear()
    with pytest.raises(oauth.OAuthError, match="invalid_grant.*unop oauth login work"):
        oauth.resolve("work", origin=ORIGIN)


def test_a_token_goes_only_to_its_origins(home: Path, provider: Provider) -> None:
    login(provider, origins=["https://api.example.com"])
    assert oauth.resolve("work", origin=ORIGIN)
    for other in ("https://evil.example.com:443", "http://api.example.com:80", ""):
        with pytest.raises(oauth.OAuthError, match="is not for"):
            oauth.resolve("work", origin=other)
    login(provider)  # a second login keeps the options
    with pytest.raises(oauth.OAuthError, match="is not for"):
        oauth.resolve("work", origin="https://evil.example.com:443")


@pytest.mark.parametrize("change, words", [
    ({"token_url": "http://idp.example.com/token"}, "https"), ({"auth_url": "ftp://x"}, "not a URL"), ({"client_id": ""}, "--client-id"),
    ({"redirect": "http://example.com/callback"}, "this computer"), ({"redirect": "https://127.0.0.1/callback"}, "this computer"), ({"origins": ["x"]}, "not an origin")])
def test_wrong_settings_are_refused(home: Path, provider: Provider, change: dict[str, Any], words: str) -> None:
    with pytest.raises(oauth.OAuthError, match=words):
        login(provider, **change)
    assert provider.requests == []


@pytest.mark.parametrize("name", ["../x", "a/b", "", "A", ".x"])
def test_a_profile_name_is_not_a_path(home: Path, name: str) -> None:
    with pytest.raises(oauth.OAuthError, match="profile name"):
        oauth.resolve(name, origin=ORIGIN)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_file_that_others_can_read_is_refused(home: Path, provider: Provider) -> None:
    login(provider)
    file(home).chmod(0o644)
    with pytest.raises(oauth.OAuthError, match="other users"):
        oauth.resolve("work", origin=ORIGIN)


def test_presets_come_from_plugins(sandbox: Sandbox, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("unop.plugins.entry_points", lambda group: [])
    assert oauth.presets() == {}
    with pytest.raises(oauth.OAuthError, match="unop-oauth-presets, or give --auth-url"):
        oauth.preset("demo")

    def plugin(name: str) -> None:
        folder = home / ".config/unop/plugins" / name
        folder.mkdir(parents=True)
        (folder / "plugin.toml").write_text(f'[plugin]\nprovides = ["oauth_presets:{name}"]\nentrypoint = "presets_{name}:presets"\n')
        (folder / f"presets_{name}.py").write_text('def presets(): return {"demo": {"auth_url": "https://a", "token_url": "https://b", "default_scopes": "read"}}\n')

    plugin("one")
    assert oauth.preset("demo") == {"auth_url": "https://a", "token_url": "https://b", "scope": "read"}
    with pytest.raises(oauth.OAuthError, match="Known: demo"):
        oauth.preset("other")
    plugin("two")  # the client secret goes to the address of a preset
    with pytest.raises(oauth.OAuthError, match="two plugins have the preset demo"):
        oauth.presets()
    result = sandbox.cli("oauth", "login", "work", "--preset", "absent", "--client-id", "c", "--no-browser")
    assert result.code == 1 and "no preset absent" in result.err and "Traceback" not in result.err


WORK = '''
@wf.step("work")
async def work(ctx):
    first = await ctx.request("api", "GET", "/v1/a")
    second = await ctx.request("api", "GET", "/v1/b")
    return [first.body, second.body]
'''


def test_a_run_renews_the_token_and_the_journal_has_none(sandbox: Sandbox, provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(sandbox.home))
    monkeypatch.setenv("USERPROFILE", str(sandbox.home))
    provider.life = 1  # each token is near its end, thus each request renews it
    login(provider)
    sandbox.policy.write_text(sandbox.policy.read_text().replace("env://UNOP_TEST_TOKEN", "oauth://work"))
    sandbox.write(WORK, accept=False)
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace("env://UNOP_TEST_TOKEN", "oauth://work"))
    sandbox.accept()
    result = sandbox.run()
    assert result.code == 0, result
    assert [hit.auth for hit in sandbox.api.hits] == ["Bearer access+token/1", "Bearer access+token/2"]
    assert [item["echo"] for item in result.json["output"]] == ["Bearer [REDACTED]"] * 2
    shown = result.out + result.err + sandbox.cli("logs", result.json["run_id"], "--jsonl").out + sandbox.cli("oauth", "status").out
    data = shown.encode() + b"".join(path.read_bytes() for path in sandbox.db.parent.rglob("*") if path.is_file())
    assert not re.search(rb"(access|refresh)\+token", data)


def test_the_commands(sandbox: Sandbox, provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "no OAuth profiles" in sandbox.cli("oauth", "status").out
    sandbox.write(WORK, accept=False)
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace("env://UNOP_TEST_TOKEN", "oauth://work"))
    sandbox.policy.unlink()
    assert "unop oauth login work" in sandbox.cli("check", "workflow.py").out
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "oauth", "login", "work", "--no-browser", "--auth-url", f"{provider.url}/authorize", "--token-url",
                                f"{provider.url}/token", "--revoke-url", f"{provider.url}/revoke", "--client-id", "c"], cwd=sandbox.work, env=sandbox.env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert process.stderr
    url = next(line.strip() for line in process.stderr if "/authorize?" in line)
    urlopen(dict(parse_qsl(urlsplit(url).query))["redirect_uri"] + "?" + urlencode(provider.authorize(url))).read()
    out, _ = process.communicate(timeout=20)
    assert process.returncode == 0 and 'secret_ref = "oauth://work"' in out and "token/" not in out
    status = sandbox.cli("oauth", "status").out
    assert "work  valid until" in status and "renewal: yes" in status
    assert "The provider revoked the token" in sandbox.cli("oauth", "revoke", "work").out
    assert provider.requests[-1][:2] == ("/revoke", {"token": "refresh+token/0", "client_id": "c"})
    assert not (sandbox.home / ".config/unop/oauth/work.json").exists() and sandbox.cli("oauth", "revoke", "work").code == 1
