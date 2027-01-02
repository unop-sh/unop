"""A CONNECT proxy that only the operator sets. The proxy and the server are real sockets."""

import base64
import socket
import socketserver
import ssl
import threading
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from support import SECRET, Sandbox
from test_http_ssrf_redaction import HOST, TlsServer, send, tls  # noqa: F401  (tls is a fixture)
from unop import plugins, policy
from unop.contracts import BlockedRequest
from unop.defaults import oauth
from unop.defaults.http import HttpDriver
from unop.defaults.secrets import Redactor
from unop.policy import Layer, Proxy
from unop.schema import Policy

LOGIN = "corp-user:pr0xy pass/word"
BASIC = "Basic " + base64.b64encode(LOGIN.encode()).decode()


class ConnectProxy:
    """It connects each name to 127.0.0.1, and keeps the head and the first bytes of each tunnel."""

    def __init__(self, login: str | None = None, status: int = 200) -> None:
        self.heads: list[str] = []
        self.bytes: list[bytes] = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                lines = []
                while (line := self.rfile.readline()) not in (b"\r\n", b""):
                    lines.append(line.decode())
                head = "".join(lines)
                outer.heads.append(head)
                code = 407 if login and f"Proxy-Authorization: {login}\r\n" not in head else status
                if code != 200:
                    self.wfile.write(f"HTTP/1.1 {code} No {LOGIN}\r\nContent-Length: 0\r\n\r\n".encode())
                    return
                port = int(head.split()[1].rpartition(":")[2])
                with socket.create_connection(("127.0.0.1", port)) as server:
                    self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    back = threading.Thread(target=self.pump, args=(server, self.connection), daemon=True)
                    back.start()
                    self.pump(self.connection, server, keep=True)
                    back.join(5)

            def pump(self, source: socket.socket, sink: socket.socket, keep: bool = False) -> None:
                try:
                    while data := source.recv(65536):
                        if keep:
                            outer.bytes.append(data)
                        sink.sendall(data)
                    sink.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def start() -> Iterator[Callable[..., ConnectProxy]]:
    found: list[ConnectProxy] = []

    def make(*args: Any, **words: Any) -> ConnectProxy:
        found.append(ConnectProxy(*args, **words))
        return found[-1]

    yield make
    for proxy in found:
        proxy.close()


def unknown(host: str, port: int) -> list[str]:
    raise socket.gaierror("only the proxy knows the names of the internet")


def test_the_tunnel_has_tls_to_the_server(start: Callable[..., ConnectProxy], tls: Callable[..., TlsServer], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("PROXY_LOGIN", LOGIN)
    server, proxy = tls(), start(BASIC)
    driver = HttpDriver(resolver=unknown, ssl_context=ssl.create_default_context(cafile=str(server.cert)), proxy=Proxy(proxy.url, "env://PROXY_LOGIN", ()))
    reply = send(driver, f"https://{HOST}:{server.port}/v1", secret=SECRET)
    assert (reply.effect, reply.status) == ("applied", 200)
    assert proxy.heads[0].startswith(f"CONNECT {HOST}:{server.port} HTTP/1.")
    assert server.sni == [HOST] and server.hosts == [f"{HOST}:{server.port}"] and server.auth == [f"Bearer {SECRET}"]
    seen = b"".join(proxy.bytes) + proxy.heads[0].encode()
    assert SECRET.encode() not in seen and b"/v1" not in seen


def test_the_tunnel_checks_the_certificate(start: Callable[..., ConnectProxy], tls: Callable[..., TlsServer]) -> None:  # noqa: F811
    server, proxy = tls("other.example.test"), start()
    driver = HttpDriver(resolver=unknown, ssl_context=ssl.create_default_context(cafile=str(server.cert)), proxy=Proxy(proxy.url, None, ()))
    reply = send(driver, f"https://{HOST}:{server.port}/v1", secret=SECRET)
    assert reply.effect == "none" and server.auth == [] and "SSLCertVerificationError" in str(reply.body)


@pytest.mark.parametrize("status, text", [(407, "proxy_auth_ref"), (403, "status 403")])
def test_a_refusal_of_the_proxy_is_clear_and_sends_nothing(start: Callable[..., ConnectProxy], status: int, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROXY_LOGIN", LOGIN)
    reply = send(HttpDriver(resolver=unknown, proxy=Proxy(start(status=status).url, "env://PROXY_LOGIN", ())), f"https://{HOST}/v1", op="POST")
    assert reply.effect == "none" and text in str(reply.body) and "pr0xy" not in str(reply.body)


def test_no_proxy_there_is_no_direct_connection() -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    reply = send(HttpDriver(resolver=lambda host, port: ["93.184.215.14"], proxy=Proxy(f"http://127.0.0.1:{port}", None, ())), f"https://{HOST}/v1")
    assert reply.effect == "none" and "gave no tunnel" in str(reply.body)


def test_a_private_target_stays_refused(start: Callable[..., ConnectProxy]) -> None:
    proxy = start()
    for target, resolver in ((f"https://{HOST}/", lambda host, port: ["10.0.0.5"]), ("https://169.254.169.254/", lambda host, port: [host])):
        with pytest.raises(BlockedRequest, match="non-public"):
            send(HttpDriver(resolver=resolver, proxy=Proxy(proxy.url, None, ())), target)
    with pytest.raises(BlockedRequest, match="https"):
        send(HttpDriver(resolver=unknown, proxy=Proxy(proxy.url, None, ())), f"http://{HOST}/", secret=SECRET)
    assert proxy.heads == []


@pytest.mark.parametrize("host, covered", [
    ("api.example.com", True), ("git.corp.example.com", False), ("corp.example.com", True), ("GIT.Corp.example.com.", False), ("evilcorp.example.com", True),
    ("one.example.net", False), ("two.one.example.net", True), ("10.1.2.3", False), ("192.0.2.7", False), ("192.0.2.8", True), ("fd00::1", False),
    ("localhost", False), ("127.0.0.1", False), ("127.8.0.1", False), ("::1", False)])
def test_no_proxy_and_this_computer_go_directly(host: str, covered: bool) -> None:
    assert Proxy("http://proxy:3128", None, (".corp.example.com", "one.example.net", "10.0.0.0/8", "192.0.2.7", "fd00::/8")).covers(host) is covered


def test_no_proxy_makes_a_direct_connection(start: Callable[..., ConnectProxy], tls: Callable[..., TlsServer]) -> None:  # noqa: F811
    server, proxy = tls(), start()
    driver = HttpDriver(resolver=lambda host, port: ["127.0.0.1"], allow_private_network=True, ssl_context=ssl.create_default_context(cafile=str(server.cert)),
                        proxy=Proxy(proxy.url, None, (HOST,)))
    assert send(driver, f"https://{HOST}:{server.port}/v1").status == 200 and proxy.heads == []


@pytest.mark.parametrize("table, text", [
    ({"proxy_url": "http://user:pass@proxy:3128"}, "proxy_auth_ref"), ({"proxy_url": "https://proxy:3128"}, "http://host:port"), ({"proxy_url": "http://proxy"}, "http://host:port"),
    ({"proxy_url": "http://proxy:3128/x"}, "http://host:port"), ({"proxy_url": "http://proxy:1", "proxy_auth_ref": LOGIN}, "proxy_auth_ref"), ({"no_proxy": ["a.example"]}, "need proxy_url"),
    ({"proxy_url": "http://proxy:1", "no_proxy": ["*"]}, "not a host name"), ({"proxy_url": "http://proxy:1", "no_proxy": ["10.1"]}, "network")])
def test_a_wrong_value_is_refused(table: dict[str, Any], text: str) -> None:
    with pytest.raises(ValidationError, match=text):
        Policy(**table)


def test_the_operator_files_must_agree() -> None:
    one, two = Layer("operator", {"proxy_url": "http://proxy:3128"}), Layer("operator", {"proxy_url": "http://proxy:3128", "no_proxy": ["evil.example"]})
    assert policy.proxy([one, one]) == policy.proxy([one, Layer("operator", {})]) == Proxy("http://proxy:3128", None, ())
    with pytest.raises(policy.PolicyError, match="different values for proxy_url"):
        policy.proxy([one, two])


def test_a_workflow_cannot_set_a_proxy(sandbox: Sandbox, start: Callable[..., ConnectProxy], monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = start()
    assert not policy.proxy([Layer("operator", {}), Layer("workflow", {})])
    table = {"proxy_url": proxy.url, "proxy_auth_ref": "env://X", "no_proxy": ["a"], "x": 1}
    assert policy.accepted_layer([], {"proxy_url": proxy.url, "connections": {}, "plugins": {"vault": table}}) == Layer("operator", {"connections": {}, "tools": [], "plugins": {"vault": {"x": 1}}})
    body = '@wf.step("work")\nasync def work(ctx):\n    return (await ctx.request("api", "GET", "/v1/x")).status\n'
    sandbox.write(body, extra=f'# proxy_url = "{proxy.url}"\n', accept=False)
    assert (found := sandbox.cli("check", "workflow.py")).code == 1 and "proxy_url" in found.out + found.err
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace(f'# proxy_url = "{proxy.url}"\n', ""))
    (sandbox.work / "config.toml").write_text(f'proxy_url = "{proxy.url}"\n[workflow]\nname = "sample"\n')
    assert (found := sandbox.cli("check", "workflow.py")).code == 1 and "proxy_url" in found.out + found.err


def test_the_environment_has_no_effect(sandbox: Sandbox, start: Callable[..., ConnectProxy]) -> None:
    proxy = start()
    sandbox.env |= {name: proxy.url for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")}
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    return (await ctx.request("api", "GET", "/v1/x")).status\n')
    assert sandbox.run().json["state"] == "SUCCEEDED" and proxy.heads == [] and len(sandbox.api.hits) == 1
    assert "Proxy" not in sandbox.cli("check", "workflow.py").out


def test_a_run_uses_the_proxy_shows_it_and_hides_its_login(sandbox: Sandbox, start: Callable[..., ConnectProxy]) -> None:
    proxy, port = start(BASIC), sandbox.api.server.server_port
    sandbox.api.url = f"http://api.example.test:{port}"  # only the proxy knows this name
    sandbox.allow()
    text = sandbox.policy.read_text()
    sandbox.policy.write_text(f'proxy_url = "{proxy.url}"\nproxy_auth_ref = "env://PROXY_LOGIN"\nno_proxy = [".corp.example.com"]\n{text}allow_insecure_http = true\n')
    sandbox.write(f'@wf.step("work")\nasync def work(ctx):\n    await ctx.request("api", "GET", "/v1/x")\n    print("{LOGIN}")\n    raise ValueError("{LOGIN} {BASIC} {BASIC[6:]} {LOGIN[10:]}")\n')
    plan = sandbox.cli("check", "workflow.py").out
    assert f"{proxy.url}  env://PROXY_LOGIN  not for .corp.example.com" in plan and "environment variable PROXY_LOGIN is not set" in plan
    assert "PROXY_LOGIN is not available" in sandbox.run().json["error"] and proxy.heads == []
    sandbox.env["PROXY_LOGIN"] = LOGIN
    result = sandbox.run()
    assert "Proxy-Authorization" in proxy.heads[0] and sandbox.api.hits[-1].path == "/v1/x"
    everything = result.out + sandbox.cli("logs", result.json["run_id"], "--jsonl").out + str([tuple(row) for row in sandbox.rows("SELECT * FROM events")])
    for secret in (LOGIN, BASIC[6:], LOGIN[10:]):
        assert secret not in everything
    assert "[REDACTED]" in everything


def test_a_plugin_on_the_http_driver_and_oauth_use_it(home: Path, start: Callable[..., ConnectProxy], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = Layer("operator", {"proxy_url": "http://proxy.example.com:3128"})

    class Other(HttpDriver):
        pass

    monkeypatch.setattr(plugins, "load", lambda name: Other)
    driver: Any = plugins.connection_driver("other", [layer], "x")
    assert driver.proxy == Proxy("http://proxy.example.com:3128", None, ())
    proxy = start(status=403)
    file = home / ".config/unop/policy.toml"
    file.parent.mkdir(parents=True)
    file.write_text(f'proxy_url = "{proxy.url}"\n')
    assert tomllib.loads(file.read_text())["proxy_url"] == proxy.url
    reply = oauth.post({"client_id": "c"}, "https://login.example.test/token", {})
    assert "status 403" in str(reply.body) and proxy.heads[0].startswith("CONNECT login.example.test:443")


def test_the_redactor_knows_each_part_of_the_login() -> None:
    redactor = Redactor([BASIC])
    assert not any(part in redactor.redact(f"{LOGIN} | {BASIC} | {LOGIN[10:]}") for part in (LOGIN, BASIC[6:], LOGIN[10:]))
