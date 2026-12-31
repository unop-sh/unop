"""V01_CONTRACT.md section 3.6."""

import asyncio
import base64
import http.client
import http.server
import ipaddress
import json
import socket
import ssl
import subprocess
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from support import SECRET, MockApi, Sandbox
from unop.contracts import Request, Response
from unop.defaults.http import BlockedRequest, HttpDriver, PinnedHTTPSConnection, is_public
from unop.defaults.secrets import LocalSecretProvider, Redactor

HOST = "api.example.test"


class TlsServer:
    def __init__(self, directory: Path, name: str, address: str) -> None:
        self.sni: list[str | None] = []
        self.hosts: list[str | None] = []
        self.auth: list[str | None] = []
        self.redirect: str | None = None
        self.cert = directory / f"{name}.pem"
        key = directory / f"{name}.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                        "-addext", f"subjectAltName=DNS:{name}", "-keyout", str(key), "-out", str(self.cert)],
                       check=True, capture_output=True)
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None: ...

            def do_GET(self) -> None:
                outer.hosts.append(self.headers.get("Host"))
                outer.auth.append(self.headers.get("Authorization"))
                self.send_response(302 if outer.redirect else 200)
                if outer.redirect:
                    self.send_header("Location", outer.redirect)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        class Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in address else socket.AF_INET

            def handle_error(self, request: Any, client_address: Any) -> None: ...

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key)
        context.sni_callback = lambda sock, server_name, ctx: self.sni.append(server_name)
        self.server = Server((address, 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def tls(tmp_path: Path) -> Iterator[Callable[..., TlsServer]]:
    servers: list[TlsServer] = []

    def start(name: str = HOST, address: str = "127.0.0.1") -> TlsServer:
        servers.append(TlsServer(tmp_path, name, address))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


def send(driver: HttpDriver, target: str, *, op: str = "GET", secret: str | None = None, key: str = "k1",
         timeout_s: float = 5) -> Response:
    request = driver.canonicalize(Request("api", op, target, {"json": {"name": "a"}} if op == "POST" else {}))
    return asyncio.run(driver.send(request, secret, key, timeout_s))


@pytest.fixture
def no_socket(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    opened: list[Any] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        opened.append(args)
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return opened


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_connects_to_pinned_ip_and_verifies_original_name(tls: Callable[..., TlsServer], address: str) -> None:
    server = tls(address=address)
    answers = [[address], ["203.0.113.9"]]  # a second lookup would give a different host
    lookups: list[str] = []

    def resolver(host: str, port: int) -> list[str]:
        lookups.append(host)
        return answers[len(lookups) - 1]

    driver = HttpDriver(resolver=resolver, allow_private_network=True,
                        ssl_context=ssl.create_default_context(cafile=str(server.cert)))
    response = send(driver, f"https://{HOST}:{server.port}/v1", secret=SECRET)
    assert response.status == 200
    assert (lookups, server.sni, server.hosts) == ([HOST], [HOST], [f"{HOST}:{server.port}"])
    assert SECRET in (server.auth[0] or "")


def test_certificate_mismatch_sends_nothing(tls: Callable[..., TlsServer]) -> None:
    server = tls("other.example.test")
    context = ssl.create_default_context(cafile=str(server.cert))
    connection = PinnedHTTPSConnection(HOST, server.port, pinned_ip="127.0.0.1", context=context, timeout=5)
    with pytest.raises(ssl.SSLCertVerificationError):
        connection.request("GET", "/v1")
    driver = HttpDriver(resolver=lambda host, port: ["127.0.0.1"], allow_private_network=True, ssl_context=context)
    assert send(driver, f"https://{HOST}:{server.port}/v1", secret=SECRET).effect == "none"
    assert server.hosts == []


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
    "::1", "::", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe",
    "64:ff9b:1::a9fe:a9fe", "64:ff9b:1:a9fe:a9:fe00::", "64:ff9b:1::808:808", "64:ff9b:1:ffff:ffff:ffff:ffff:ffff"])
def test_non_public_address_is_blocked_before_connect(address: str, no_socket: list[Any]) -> None:
    with pytest.raises(BlockedRequest):
        send(HttpDriver(resolver=lambda host, port: [address]), f"https://{HOST}/v1")
    literal = f"[{address}]" if ":" in address else address
    with pytest.raises(BlockedRequest):
        send(HttpDriver(resolver=lambda host, port: [address]), f"https://{literal}/v1")
    assert no_socket == []


def test_one_private_answer_blocks_the_request(no_socket: list[Any]) -> None:
    with pytest.raises(BlockedRequest):
        send(HttpDriver(resolver=lambda host, port: ["93.184.215.14", "10.0.0.5"]), f"https://{HOST}/v1")
    assert no_socket == []


@pytest.mark.parametrize("address", ["64:ff9b:1::", "64:ff9b:1::808:808", "64:ff9b:1:ffff:ffff:ffff:ffff:ffff"])
def test_local_nat64_is_not_public_also_if_python_says_so(address: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ipaddress.IPv6Address, "is_global", True)
    assert not is_public(address) and is_public("64:ff9b:2::1") and is_public("64:ff9b::808:808")


@pytest.mark.parametrize("target", ["file:///etc/passwd", "ftp://api.example.test/v1", "https://user:pw@api.example.test/v1",
                                    "https:///v1", "https://api.example.test/v1\r\nX-Injected: 1"])
def test_unsafe_target_is_blocked(target: str, no_socket: list[Any]) -> None:
    with pytest.raises(BlockedRequest):
        send(HttpDriver(resolver=lambda host, port: ["93.184.215.14"]), target)
    assert no_socket == []


def test_cross_host_redirect_is_not_followed(tls: Callable[..., TlsServer]) -> None:
    first, second = tls(), tls("other.example.test")
    first.redirect = f"https://other.example.test:{second.port}/v1"
    context = ssl.create_default_context(cafile=str(first.cert))
    context.load_verify_locations(str(second.cert))
    lookups: list[str] = []

    def resolver(host: str, port: int) -> list[str]:
        lookups.append(host)
        return ["127.0.0.1"]

    send(HttpDriver(resolver=resolver, allow_private_network=True, ssl_context=context),
         f"https://{HOST}:{first.port}/v1", secret=SECRET)
    assert (len(first.hosts), second.hosts, lookups) == (1, [], [HOST])


def test_driver_classifies_from_the_method() -> None:
    driver = HttpDriver()
    risks = {op: driver.classify(Request("api", op, f"https://{HOST}/v1", {}))
             for op in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "FROB")}
    assert risks == {"GET": "read", "HEAD": "read", "POST": "mutate", "PUT": "mutate", "PATCH": "mutate",
                     "DELETE": "mutate", "FROB": "mutate"}


@pytest.mark.parametrize("script, effect", [("ok", "applied"), ("reject", "none"), ("lost", "unknown"), ("drop", "unknown")])
def test_effect_follows_the_evidence(api: MockApi, script: str, effect: str) -> None:
    api.script.append(script)
    response = send(HttpDriver(allow_private_network=True), api.url + "/v1/items", op="POST", key="key-7")
    assert response.effect == effect
    assert api.hits[0].key == "key-7"


def test_refused_connection_has_no_effect() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert send(HttpDriver(allow_private_network=True), f"http://127.0.0.1:{port}/v1", op="POST").effect == "none"


def encoded_forms(secret: str) -> list[str]:
    """Raw, URL, and Base64 forms. The Basic-auth forms put the secret at each Base64 offset."""
    forms = [secret, urllib.parse.quote(secret), urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret),
             base64.b64encode(secret.encode()).decode(), base64.urlsafe_b64encode(secret.encode()).decode()]
    for user in ("u:", "us:", "usr:"):
        whole = base64.b64encode((user + secret).encode()).decode().rstrip("=")
        start = -(-len(user) * 8 // 6)  # first character that contains only secret bits
        forms.append(whole[start:-1])
    return forms


@pytest.mark.parametrize("secret", [SECRET, "plain-token-123"])
def test_redactor_removes_each_form(secret: str) -> None:
    redactor = Redactor([secret])
    for form in encoded_forms(secret):
        assert form not in redactor.redact(f"error: <{form}> end")
    for user in ("u:", "us:", "usr:"):
        header = "Basic " + base64.b64encode((user + secret).encode()).decode()
        clean = redactor.redact(header)
        assert not [form for form in encoded_forms(secret) if form in clean]
    assert redactor.redact("no secret here") == "no secret here"


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.parametrize("scheme", ["Basic", "basic", "BASIC "])
def test_basic_hides_the_password_and_each_part(scheme: str) -> None:
    value = basic("admin", "Sup3r&Secret+x").replace("Basic", scheme, 1)
    clean = Redactor([value]).redact
    for form in (value, value.split()[1], "admin:Sup3r&Secret+x", *encoded_forms("Sup3r&Secret+x")):
        assert form not in clean(f"error: <{form}> end"), form
    assert clean("the admin is here") == "the admin is here"  # the user name alone is ordinary text


def test_basic_with_the_key_as_the_user_name() -> None:
    for password in ("", "X"):  # a common form for an API key
        clean = Redactor([basic("sk_live_12345", password)]).redact
        assert "sk_live_12345" not in clean("bad key sk_live_12345") and clean("X-Ray") == "X-Ray"


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "Token"])
def test_a_scheme_with_a_token_hides_the_token(scheme: str) -> None:
    clean = Redactor([f"{scheme} tok-12345"]).redact
    assert "tok-12345" not in clean("invalid token tok-12345") and clean(scheme) == scheme


@pytest.mark.parametrize("value", ["Basic", "Basic ", "Basic !!!", "Basic YWJj", "Basic /w==", "Basic Og=="])
def test_a_wrong_basic_value_does_not_stop_the_redactor(value: str) -> None:
    assert Redactor([value]).redact(f"<{value}>") == "<[REDACTED]>" and Redactor([value]).redact("a: b") == "a: b"


def test_the_password_of_basic_never_reaches_the_journal(sandbox: Sandbox) -> None:
    sandbox.env["UNOP_TEST_TOKEN"] = basic("admin", "Sup3rSecret!x")
    sandbox.write('''import base64
@wf.step("work")
async def work(ctx):
    header = str((await ctx.request("api", "GET", "/v1/echo")).body)
    return [header, "Sup3rSecret!x", "admin:Sup3rSecret!x"]
''')
    result = sandbox.run()
    assert result.code == 0 and sandbox.api.hits[0].auth == sandbox.env["UNOP_TEST_TOKEN"]
    stored = b"".join(p.read_bytes() for p in (sandbox.work / ".runtime").rglob("*") if p.is_file())
    for form in ("Sup3rSecret!x", basic("admin", "Sup3rSecret!x")[6:]):
        assert form not in result.out + result.err + stored.decode(errors="replace")


def test_empty_secret_does_not_change_text() -> None:
    assert Redactor([""]).redact("abc") == "abc"


def test_local_secret_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNOP_TEST_TOKEN", SECRET)
    path = tmp_path / "token"
    path.write_text(SECRET)
    provider = LocalSecretProvider()
    origin = f"https://{HOST}"
    assert provider.resolve("env://UNOP_TEST_TOKEN", origin=origin) == SECRET
    assert provider.resolve(f"file://{path}", origin=origin) == SECRET
    with pytest.raises(LookupError) as error:
        provider.resolve("env://UNOP_ABSENT", origin=origin)
    assert "UNOP_ABSENT" in str(error.value)


def test_secret_never_reaches_runner_journal_or_output(sandbox: Sandbox) -> None:
    prompts = sandbox.work / "prompts"
    sandbox.env["UNOP_TEST_PROMPTS"] = str(prompts)
    sandbox.write('''import runners
wf = Workflow(runner=runners.SuspendingRunner())
@wf.step("triage")
async def triage(ctx):
    reply = await ctx.request("api", "GET", "/v1/echo")   # the server returns the Authorization header
    print(reply)
    return await ctx.agent.run(f"Summarize {reply.body}", output_type=str)
''')
    result = sandbox.run()
    assert result.code == 0
    assert SECRET in sandbox.api.hits[0].auth
    stored = b"".join(p.read_bytes() for p in (sandbox.work / ".runtime").rglob("*") if p.is_file())
    text = result.out + result.err + prompts.read_text() + stored.decode(errors="replace")
    forms = encoded_forms(SECRET) + [json.dumps(SECRET)[1:-1]]
    assert not [form for form in forms if form in text]


def test_a_deep_answer_stays_text() -> None:
    """json.loads raises RecursionError, and the effect of a sent request must stay known."""
    from unop.defaults.http import _decode
    raw = b"[" * 200_000
    assert _decode(raw) == raw.decode()
