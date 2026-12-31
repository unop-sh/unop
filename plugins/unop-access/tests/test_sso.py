"""OpenID Connect and a trusted proxy: a mock identity provider on this computer, and real servers."""

import base64
import hashlib
import hmac
import http.client
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from unop_access import Access, AccessError, sso

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "ask"
# tools = ["note"]
# ///
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall

class Model:
    def spec(self, model):
        return RunnerSpec("model", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        await invoke(ToolCall("1", "note", {"text": "hi"}))
        return AgentDone("done", "m", {})

wf = Workflow(runner=Model())

@wf.tool(irreversible=True)
async def note(ctx, text: str) -> str:
    return text

@wf.step("work")
async def work(ctx) -> str:
    return await ctx.agent.run("go", tools=["note"])
'''
RSA, OTHER, EC = rsa.generate_private_key(65537, 2048), rsa.generate_private_key(65537, 2048), ec.generate_private_key(ec.SECP256R1())
ROLES = {"sre": "approver", "dev": "operator", "root": "admin", "staff": "viewer"}


class Idp:
    """Discovery, keys, authorization, and the token endpoint with PKCE. The next sign-in is for self.claims."""

    def __init__(self) -> None:
        self.keys: dict[str, Any] = {"r1": (RSA, "RS256"), "e1": (EC, "ES256")}
        self.claims: dict[str, Any] = {}
        self.codes: dict[str, dict[str, str]] = {}
        self.seen: list[str] = []
        self.name: str | None = None
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def reply(self, value: Any, status: int = 200, **headers: str) -> None:
                body = json.dumps(value).encode()
                self.send_response(status)
                for name, text in {"Content-Type": "application/json", "Content-Length": str(len(body)), **headers}.items():
                    self.send_header(name, text)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                url = urlsplit(self.path)
                idp.seen.append(url.path)
                if url.path == "/.well-known/openid-configuration":
                    self.reply({"issuer": idp.name or idp.issuer, "authorization_endpoint": f"{idp.issuer}/authorize", "token_endpoint": f"{idp.issuer}/token", "jwks_uri": f"{idp.issuer}/keys"})
                elif url.path == "/keys":
                    self.reply(idp.jwks())
                else:
                    query = {key: values[0] for key, values in parse_qs(url.query).items()}
                    idp.codes[code := secrets.token_hex(8)] = query
                    self.reply({}, 302, Location=f"{query['redirect_uri']}?{urlencode({'code': code, 'state': query['state']})}")

            def do_POST(self) -> None:
                form = {key: values[0] for key, values in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
                query = idp.codes.pop(form["code"], None)
                proof = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
                if query is None or proof != query["code_challenge"] or form["redirect_uri"] != query["redirect_uri"] or form["client_secret"] != "client-secret":
                    return self.reply({"error": "invalid_grant"}, 400)
                self.reply({"access_token": "opaque", "id_token": idp.token(**{"nonce": query["nonce"]} | idp.claims)})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.issuer = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def jwks(self) -> dict[str, Any]:
        make = {"RS256": jwt.algorithms.RSAAlgorithm.to_jwk, "ES256": jwt.algorithms.ECAlgorithm.to_jwk}
        return {"keys": [{**json.loads(make[alg](key.public_key())), "kid": kid, "use": "sig"} for kid, (key, alg) in self.keys.items()]}

    def token(self, kid: str = "r1", key: Any = None, alg: str = "", **claims: Any) -> str:
        now = int(time.time())
        body = {"iss": self.issuer, "aud": "unop", "sub": "user-1", "iat": now, "exp": now + 300, "email": "Ann@example.com", "email_verified": True, "groups": ["sre"]} | claims
        body = {name: value for name, value in body.items() if value is not None}
        return jwt.encode(body, key or self.keys[kid][0], algorithm=alg or self.keys[kid][1], headers={"kid": kid})

    def table(self, port: int = 1, **more: Any) -> dict[str, Any]:
        return {"oidc": {"issuer": self.issuer, "client_id": "unop", "client_secret_ref": "env://CLIENT", "redirect_uri": f"http://127.0.0.1:{port}/login/callback", "roles": ROLES} | more}


@pytest.fixture
def idp(monkeypatch: pytest.MonkeyPatch) -> Iterator[Idp]:
    monkeypatch.setenv("CLIENT", "client-secret")
    found = Idp()
    yield found
    found.server.shutdown()
    found.server.server_close()


def access(table: dict[str, Any]) -> Access:
    return Access("t" * 40, {}, "test", table)


def status(call: Callable[[], Any]) -> int:
    with pytest.raises(sso.Denied) as caught:
        call()
    return caught.value.status


# The token.


def test_a_correct_token_gives_the_name_and_the_roles(idp: Idp) -> None:
    box = access(idp.table(users={"bob@example.com": "admin"}))
    assert box.by_token(idp.token()) == ("oidc:ann@example.com", ("approver",))
    assert box.by_token(idp.token("e1", groups=["dev", "sre", "unknown", 7])) == ("oidc:ann@example.com", ("approver", "operator"))
    assert box.by_token(idp.token(email="bob@example.com", groups=None)) == ("oidc:bob@example.com", ("admin",))
    assert box.by_token(idp.token(email="bob@example.com", email_verified=False, groups=None)) == ("oidc:user-1", ())  # not a verified address
    for value in (None, 0, 1, "False", "false", "true", ""):  # None: the provider does not send the claim. Only true is a proof
        assert box.by_token(idp.token(email="bob@example.com", email_verified=value, groups=None)) == ("oidc:user-1", ()), value
    both = box.by_token(idp.token(groups=["dev", "sre"]))
    assert both and box.permits(both, "POST", "/api/runs") and box.permits(both, "POST", "/api/approvals/x") and not box.permits(both, "POST", "/api/kill-all")
    assert idp.seen == ["/.well-known/openid-configuration", "/keys"]  # one time for all tokens


def test_a_wrong_token_is_refused(idp: Idp) -> None:
    box, now = access(idp.table()), int(time.time())
    wrong = [idp.token(exp=now - 60), idp.token(nbf=now + 600), idp.token(iss="https://other.example"), idp.token(aud="other"), idp.token(aud=None), idp.token(exp=None), idp.token(sub=None),
             idp.token(key=OTHER), idp.token(kid="r1", key=EC, alg="ES256"), idp.token(sub="a/b", email=None), idp.token(email="a b@example.com")]
    wrong.append(jwt.encode({"iss": idp.issuer, "aud": "unop", "sub": "x", "iat": now, "exp": now + 60}, None, algorithm="none", headers={"kid": "r1"}))
    public = json.dumps(idp.jwks()["keys"][0]).encode()  # the public key as a shared secret
    head, body, proof = idp.token().split(".")
    start = base64.urlsafe_b64encode(b'{"alg":"HS256","kid":"r1"}').decode().rstrip("=")
    wrong.append(f"{start}.{body}." + base64.urlsafe_b64encode(hmac.new(public, f"{start}.{body}".encode(), hashlib.sha256).digest()).decode().rstrip("="))
    changed = json.loads(base64.urlsafe_b64decode(body + "=="))
    wrong += [f"{head}.{base64.urlsafe_b64encode(json.dumps(changed | {'groups': ['root']}).encode()).decode().rstrip('=')}.{proof}", "a.b.c", "..", "\udc80.a.b"]
    for token in wrong:
        assert status(lambda: box.by_token(token)) == 401, token
    assert box.by_token("no-dots") is None and box.by_token("t" * 40) == ("admin", ("admin",))


def test_new_keys_and_a_provider_without_an_answer(idp: Idp, monkeypatch: pytest.MonkeyPatch) -> None:
    box = access(idp.table())
    assert box.by_token(idp.token())
    idp.keys["r2"] = OTHER, "RS256"
    assert status(lambda: box.by_token(idp.token("r2"))) == 401  # one request in RETRY_S
    assert idp.seen.count("/keys") == 1
    monkeypatch.setattr(sso, "RETRY_S", 0)
    assert box.by_token(idp.token("r2")) and idp.seen.count("/keys") == 2
    fresh = access(idp.table())
    idp.name = "https://other.example"
    assert status(lambda: fresh.by_token(idp.token())) == 503


def test_claims_of_different_providers(idp: Idp) -> None:
    keycloak = access(idp.table(groups_claim="realm_access.roles", name_claim="preferred_username", audiences=["api"]))
    assert keycloak.by_token(idp.token(aud=["api", "x"], preferred_username="ann", realm_access={"roles": ["root"]})) == ("oidc:ann", ("admin",))
    assert status(lambda: keycloak.by_token(idp.token())) == 401  # its audience is the client
    auth0 = access(idp.table(groups_claim="https://example.com/roles"))
    assert auth0.by_token(idp.token(**{"https://example.com/roles": "dev"})) == ("oidc:ann@example.com", ("operator",))


@pytest.mark.parametrize("change, message", [({"issuer": "http://idp.example"}, "https"), ({"redirect_uri": "https://x.example/other"}, "/login/callback"),
                                             ({"client_secret_ref": "env://ABSENT"}, "ABSENT"), ({"roles": {"a": "root"}}, "roles"), ({"typo": 1}, "typo")])
def test_a_wrong_table_stops_the_start(idp: Idp, change: dict[str, Any], message: str) -> None:
    with pytest.raises(AccessError, match=message):
        access(idp.table(**change))


# The session.


def test_a_session_ends_and_nobody_can_make_one(idp: Idp, monkeypatch: pytest.MonkeyPatch) -> None:
    box = access(idp.table(session_s=60))
    url, value = box.start()
    query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
    assert query["code_challenge_method"] == "S256" and value not in url and "client-secret" not in url
    idp.codes["c"] = query
    assert status(lambda: box.finish({"code": "c", "state": "wrong"}, value)) == 401
    assert status(lambda: box.finish({"code": "c", "state": query["state"]}, access(idp.table()).start()[1])) == 401  # the value of a different browser
    assert status(lambda: box.finish({"error": "access_denied", "state": query["state"]}, value)) == 401
    session = box.finish({"code": "c", "state": query["state"]}, value)
    assert box.by_cookie(session) == ("oidc:ann@example.com", ("approver",))
    body, proof = session.split(".")
    forged = base64.urlsafe_b64encode(json.dumps(["oidc:ann@example.com", ["admin"], 9999999999]).encode()).decode().rstrip("=")
    for bad in (f"{forged}.{proof}", body, f"{body}.", "", ".", "\udc80.x"):
        assert box.by_cookie(bad) is None
    assert access(idp.table(session_s=60, roles={})).by_cookie(session) is None  # a new table ends the sessions
    idp.codes["d"], idp.claims = query, {"nonce": "of-a-different-sign-in"}
    assert status(lambda: box.finish({"code": "d", "state": query["state"]}, value)) == 401
    idp.codes["e"], idp.claims = query, {"groups": []}
    assert status(lambda: box.finish({"code": "e", "state": query["state"]}, value)) == 403
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 700)
    assert box.by_cookie(session) is None and status(lambda: box.finish({"code": "c", "state": query["state"]}, value)) == 401


# The proxy.


def headers(*pairs: tuple[str, str]) -> Message:
    found = Message()
    for name, value in pairs:
        found[name] = value
    return found


def test_only_the_proxy_can_name_a_user() -> None:
    box = access({"proxy": {"networks": ["10.1.0.0/16", "fd00::1/128"], "roles": ROLES | {"*": "viewer"}}})
    ann = headers(("X-Forwarded-User", "ann@example.com"), ("X-Forwarded-Groups", "dev, sre"))
    for address in ("10.1.2.3", "::ffff:10.1.2.3", "fd00::1"):
        assert box.by_proxy(address, ann) == ("proxy:ann@example.com", ("approver", "operator", "viewer"))
    for address in ("10.2.0.1", "127.0.0.1", "::1", "fd00::2", "::ffff:10.2.0.1"):
        assert box.by_proxy(address, ann) is None
    assert box.by_proxy("10.1.2.3", headers()) is None
    for bad in (headers(("X-Forwarded-User", "ann"), ("x-forwarded-user", "admin")), headers(("X-Forwarded-User", "a/b")), headers(("X-Forwarded-User", "")),
                headers(("X-Forwarded-User", "ann"), ("X-Forwarded-Groups", "dev"), ("X-Forwarded-Groups", "root"))):
        assert status(lambda: box.by_proxy("10.1.2.3", bad)) == 401
    other = access({"proxy": {"networks": ["10.0.0.0/8"], "user_header": "Remote-User", "users": {"bob": "admin"}}})
    assert other.by_proxy("10.0.0.1", ann) is None and other.by_proxy("10.0.0.1", headers(("Remote-User", "bob"))) == ("proxy:bob", ("admin",))


@pytest.mark.parametrize("table", [{"networks": []}, {"networks": ["0.0.0.0/0"]}, {"networks": ["::/0"]}, {"networks": ["10.0.0.1/8"]}, {"networks": ["x"]}, {}])
def test_an_unsafe_list_of_networks_stops_the_start(table: dict[str, Any]) -> None:
    with pytest.raises(AccessError):
        access({"proxy": table})


# The servers.


class Program:
    def __init__(self, tmp: Path, name: str, module: str, tables: str, port: int) -> None:
        self.config, self.root, self.port = tmp / name / "home/.config/unop", tmp / name / "work", port
        self.config.mkdir(parents=True)
        self.root.mkdir()
        (self.config / "policy.toml").write_text('tools = ["note"]\n')
        (self.root / "ask.py").write_text(FLOW)
        self.file = "daemon" if module == "unop_daemon.server" else "hub"
        (self.config / f"{self.file}.toml").write_text(tables)
        env = {"HOME": str(tmp / name / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), "CLIENT": "client-secret"}
        self.log = (tmp / name / "log").open("w+")
        self.process = subprocess.Popen([sys.executable, "-m", module, "--port", str(port)], env=env, cwd=self.root, text=True, stderr=self.log)
        wait(lambda: "the token is in" in self.text() or self.process.poll() is not None)
        assert self.process.poll() is None, self.text()

    def text(self) -> str:
        return Path(self.log.name).read_text()

    def send(self, method: str, path: str, body: Any = None, **more: str) -> tuple[int, Any, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request(method, path, None if body is None else json.dumps(body).encode(), {name.replace("_", "-"): value for name, value in more.items()})
        reply = connection.getresponse()
        data = reply.read()
        connection.close()
        return reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else data, reply.headers

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def sign_in(self) -> tuple[int, str, Any]:
        """What a browser does: /login/start, the provider, and /login/callback. Return the status and the session cookie."""
        begin = self.send("GET", "/login/start")
        assert begin[0] == 303 and "SameSite=Lax" in begin[2]["Set-Cookie"] and "HttpOnly" in begin[2]["Set-Cookie"]
        place = urlsplit(begin[2]["Location"])
        connection = http.client.HTTPConnection(place.netloc, timeout=10)
        connection.request("GET", f"{place.path}?{place.query}")
        back = urlsplit(connection.getresponse().headers["Location"])
        connection.close()
        end = self.send("GET", f"{back.path}?{back.query}", Cookie=begin[2]["Set-Cookie"].split(";")[0])
        return end[0], (end[2]["Set-Cookie"] or "").split(";")[0], end

    def actors(self) -> dict[str, str]:
        with sqlite3.connect(self.root / ".runtime/journal.db") as journal:
            found = dict(journal.execute("SELECT type, payload ->> 'actor' FROM events WHERE payload ->> 'actor' IS NOT NULL ORDER BY seq"))
            return found | {"approvals": journal.execute("SELECT actor FROM approvals").fetchone()[0], "steers": (journal.execute("SELECT actor FROM steers").fetchone() or [""])[0]}


def wait[T](condition: Callable[[], T], seconds: float = 30) -> T:
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "timeout"
        time.sleep(0.05)
    return value


def free() -> int:
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return int(found.getsockname()[1])


def toml(table: dict[str, Any]) -> str:
    """The [access.<kind>] tables. JSON texts and lists are also TOML."""
    lines = []
    for kind, values in table.items():
        lines += [f"[access.{kind}]", *(f"{key} = {json.dumps(value)}" for key, value in values.items() if not isinstance(value, dict))]
        for key, value in values.items():
            if isinstance(value, dict):
                lines += [f"[access.{kind}.{key}]", *(f"{json.dumps(name)} = {json.dumps(role)}" for name, role in value.items())]
    return "\n".join(lines) + "\n"


@pytest.fixture
def program(tmp_path: Path) -> Iterator[Callable[..., Program]]:
    made: list[Program] = []

    def make(name: str, module: str, table: dict[str, Any], port: int, extra: str = "") -> Program:
        made.append(Program(tmp_path, name, module, toml(table) + extra, port))
        return made[-1]

    yield make
    for item in reversed(made):
        item.process.send_signal(signal.SIGTERM)
        item.process.wait(20)
        item.log.close()


@pytest.mark.parametrize("module", ["unop_daemon.server", "unop_hub"])
def test_sign_in_and_bearer_tokens_at_a_server(program: Any, idp: Idp, module: str) -> None:
    port = free()
    box = program("one", module, idp.table(port), port)
    assert box.send("GET", "/login/options")[1] == {"sso": True, "users": True}
    state, cookie, reply = box.sign_in()
    assert state == 303 and reply[2]["Location"] == "/" and "SameSite=Strict" in reply[2]["Set-Cookie"]
    assert box.send("GET", "/api/runs", Cookie=cookie)[0] == 200
    page = box.send("GET", "/api/ui", Cookie=cookie)[1]
    assert page["user"] == {"name": "oidc:ann@example.com", "can": ["approve"]} and page["sign_out"] is True
    assert box.send("POST", "/logout", {}, Cookie=cookie)[0] == 403  # no Origin
    assert box.send("POST", "/api/kill-all", {}, Cookie=cookie, Origin=box.origin)[:2] == (403, {"error": "the user oidc:ann@example.com cannot do this"})
    assert box.send("POST", "/api/approvals/x", {}, Cookie=cookie)[0] == 403  # no Origin
    gone = box.send("POST", "/logout", {}, Cookie=cookie, Origin=box.origin)
    assert gone[0] == 200 and "=;" in gone[2]["Set-Cookie"] and "Max-Age=0" in gone[2]["Set-Cookie"]
    assert box.send("GET", "/api/runs", Cookie=cookie)[0] == 401  # a copy of the cookie is dead too
    for token, wanted in ((idp.token(), 200), (idp.token(groups=[]), 403), (idp.token(exp=int(time.time()) - 60), 401), (idp.token(key=OTHER), 401)):
        assert box.send("GET", "/api/runs", Authorization=f"Bearer {token}")[0] == wanted
    assert box.send("GET", "/login/callback?code=secret-code&state=x")[0] == 401
    idp.claims = {"groups": ["other"]}
    assert box.sign_in()[0] == 403
    assert "secret-code" not in box.text() and "code=" not in box.text()


def test_the_journal_has_the_verified_name(program: Any, idp: Idp) -> None:
    """Directly at the daemon, and through a hub with its own sign-in."""
    port, hub_port = free(), free()
    box = program("one", "unop_daemon.server", idp.table(port), port)
    hub = program("hub", "unop_hub", idp.table(hub_port), hub_port, f'[nodes.one]\nurl = "{box.origin}"\ntoken_ref = "file://{box.config}/daemon.token"\n')
    uid = f"(uid:{os.getuid()})"
    for server, base, prefix in ((box, "/api", ""), (hub, "/api/nodes/one", "admin/")):
        operator, approver = ({"Authorization": f"Bearer {idp.token(email=name, groups=[group])}"} for name, group in (("dan@example.com", "dev"), ("ann@example.com", "sre")))
        run = server.send("POST", f"{base}/runs", {"path": "ask.py"}, **operator)[1]["run_id"]
        item = wait(lambda: next((row for row in box.send("GET", "/api/approvals", **approver)[1] if row["run_id"] == run), None))
        assert server.send("POST", f"{base}/runs/{run}/steer", {"message": "Be short."}, **operator)[0] == 202
        assert server.send("POST", f"{base}/approvals/{item['approval_id']}", {"grant": True}, **operator)[0] == 403
        assert server.send("POST", f"{base}/approvals/{item['approval_id']}", {"grant": True}, **approver)[0] == 202
        wait(lambda: box.send("GET", f"/api/runs/{run}", **approver)[1]["state"] == "SUCCEEDED")
        found = box.actors()
        assert found["approval.GRANTED"] == f"{prefix}oidc:ann@example.com {uid}" and found["run.steer"] == f"{prefix}oidc:dan@example.com {uid}"
        if not prefix:
            assert (found["approvals"], found["steers"]) == (f"oidc:ann@example.com {uid}", f"oidc:dan@example.com {uid}")


@pytest.mark.parametrize("module", ["unop_daemon.server", "unop_hub"])
def test_a_proxy_at_a_server(program: Any, module: str) -> None:
    ann = {"X_Forwarded_User": "ann@example.com", "X_Forwarded_Groups": "sre"}
    good = program("good", module, {"proxy": {"networks": ["127.0.0.1/32"], "roles": ROLES}}, free())
    assert good.send("GET", "/api/runs", **ann)[0] == 200 and good.send("GET", "/api/runs")[0] == 401
    page = good.send("GET", "/api/ui", **ann)[1]
    assert page["user"]["name"].endswith("ann@example.com") and page["sign_out"] is False  # the proxy has the session
    assert good.send("POST", "/api/kill-all", {}, **ann, Origin=good.origin)[0] == 403
    assert good.send("POST", "/api/approvals/x", {}, **ann)[0] == 403  # another page cannot send it: no Origin
    assert good.send("POST", "/api/approvals/x", {}, **ann, Origin="https://other.example")[0] == 403
    assert good.send("GET", "/login/options")[1] == {"sso": False, "users": True} and good.send("GET", "/login/start")[0] == 404
    strange = program("strange", module, {"proxy": {"networks": ["10.0.0.0/8"], "roles": ROLES}}, free())
    assert strange.send("GET", "/api/runs", **ann)[0] == 401
