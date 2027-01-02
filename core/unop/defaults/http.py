"""Pinned-DNS HTTP ConnectionDriver."""

import asyncio
import base64
import contextlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
from collections.abc import Callable, Mapping, Sequence
from urllib.parse import urlencode, urlsplit

from ..contracts import BlockedRequest as BlockedRequest, Json, Request, Response, Risk
from ..policy import Proxy, origin
from .secrets import LocalSecretProvider

type Resolver = Callable[[str, int], Sequence[str]]

MAX_BODY = 10 * 1024 * 1024
NAT64 = ipaddress.ip_network("64:ff9b::/96")
LOCAL_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")  # RFC 8215. Some versions of Python say that it is public
AMBIGUOUS = {301, 302, 303, 408}  # the server can apply the request and then send one of these


def resolve(host: str, port: int) -> Sequence[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in LOCAL_NAT64:
            return False
        embedded = ip.ipv4_mapped or ip.sixtofour or (ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in NAT64 else None)
        if embedded:
            return is_public(str(embedded))
    return ip.is_global and not ip.is_multicast


class PinnedHTTPConnection(http.client.HTTPConnection):
    """Connect to pinned_ip. Send the original host name."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to pinned_ip. Verify TLS against host."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, context: ssl.SSLContext, timeout: float) -> None:
        super().__init__(host, port, context=context, timeout=timeout)
        self._pinned_ip = pinned_ip
        self._tls = context

    def connect(self) -> None:
        raw = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class ProxyError(OSError):
    """The proxy gave no tunnel. Nothing reached the server."""


def proxy_login(proxy: Proxy) -> str | None:
    """The value of the header Proxy-Authorization."""
    if not proxy.auth_ref:
        return None
    login = LocalSecretProvider().resolve(proxy.auth_ref, origin=proxy.url)
    if not re.match(r"(basic|bearer) ", login, re.I):
        return "Basic " + base64.b64encode(login.encode()).decode()
    if not login.isprintable() or not login.isascii():
        raise LookupError(f"secret {proxy.auth_ref} is not one line of plain text")
    return login


class HttpDriver:
    """Request.args: json or form = body, query = query parameters. The secret goes in the header Authorization or secret_header.

    A network error gives a Response: effect "none" if nothing was sent, else "unknown".
    A secret goes over https, or over http to this computer. allow_insecure_http permits http in a network that you trust.
    expect_content_type: a 2xx answer with a body of a different media type has the effect "unknown", such as the HTML page of a system that sleeps.
    headers: fixed headers without a secret, such as the version of an API.
    proxy: an HTTP CONNECT proxy of the operator. TLS is between this computer and the server. The proxy resolves the name of the server.
    Redirects are not followed. shortcut: timeout_s applies to each socket operation, not to the total.
    """

    idempotent = True  # it sends Idempotency-Key; the operator accepts servers that support it

    def __init__(self, *, resolver: Resolver = resolve, allow_private_network: bool = False,
                 allow_insecure_http: bool = False, secret_header: str | None = None, expect_content_type: str | None = None,
                 headers: Mapping[str, str] | None = None, ssl_context: ssl.SSLContext | None = None, proxy: Proxy | None = None) -> None:
        self.proxy = proxy
        self._resolver = resolver
        self._private = allow_private_network
        self._insecure = allow_insecure_http
        self._header = secret_header
        self._expected = expect_content_type and expect_content_type.lower()
        self._fixed = {name.title(): value for name, value in (headers or {}).items()}  # two layers can write one name in two ways
        self._context = ssl_context or ssl.create_default_context()

    def canonicalize(self, raw: Request) -> Request:
        try:
            if any(character <= " " or character > "~" for character in raw.target):
                raise ValueError("the URL has a character that must be percent-encoded")
            origin(raw.target)
        except ValueError as error:
            raise BlockedRequest(f"{raw.connection}: {error}") from error
        if unknown := set(raw.args) - {"json", "form", "query"}:
            raise BlockedRequest(f"{raw.connection}: unknown HTTP argument {sorted(unknown)[0]}")
        if "form" in raw.args and ("json" in raw.args or not isinstance(raw.args["form"], dict)):
            raise BlockedRequest(f"{raw.connection}: form must be an object, and a request has json or form")
        return raw._replace(op=raw.op.upper())

    def classify(self, req: Request) -> Risk:
        return "read" if req.op in ("GET", "HEAD") else "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        return await asyncio.to_thread(self.send_now, req, secret, external_key, timeout_s)

    def _connect(self, req: Request, secret: str | None, timeout_s: float) -> http.client.HTTPConnection:
        scheme, host, port = origin(req.target)
        if self.proxy and self.proxy.covers(host):
            return self._tunnel(self.proxy, scheme, host, port, secret, timeout_s)
        addresses = self._resolver(host, port)
        if not self._private and not all(map(is_public, addresses)):
            raise BlockedRequest(f"{host} resolves to a non-public address. The operator can permit it in the policy file: allow_private_network = true for the connection")
        if not addresses:
            raise OSError(f"{host} has no address")
        if secret and scheme == "http" and not self._insecure and not ipaddress.ip_address(addresses[0]).is_loopback:
            raise BlockedRequest(f"a secret needs an https address, and {host} has http. For your own network, the operator can set"
                                 " allow_insecure_http = true for the connection")
        connection: http.client.HTTPConnection
        if scheme == "https":
            connection = PinnedHTTPSConnection(host, port, pinned_ip=addresses[0], context=self._context, timeout=timeout_s)
        else:
            connection = PinnedHTTPConnection(host, port, pinned_ip=addresses[0], timeout=timeout_s)
        connection.connect()
        return connection

    def _tunnel(self, proxy: Proxy, scheme: str, host: str, port: int, secret: str | None, timeout_s: float) -> http.client.HTTPConnection:
        addresses: Sequence[str] = []
        with contextlib.suppress(OSError):  # in many company networks, only the proxy knows the names of the internet
            addresses = self._resolver(host, port)
        if not self._private and not all(map(is_public, addresses)):
            raise BlockedRequest(f"{host} resolves to a non-public address. The operator can add it to no_proxy, and set allow_private_network = true for the connection")
        if secret and scheme == "http" and not self._insecure:
            raise BlockedRequest(f"a secret needs an https address, and {host} has http")
        _, name, own = origin(proxy.url)
        connection = (http.client.HTTPSConnection(name, own, context=self._context, timeout=timeout_s) if scheme == "https"
                      else http.client.HTTPConnection(name, own, timeout=timeout_s))
        login = proxy_login(proxy)
        connection.set_tunnel(host, port, {"Proxy-Authorization": login} if login else {})
        try:
            connection.connect()
        except ssl.SSLError:
            connection.close()
            raise
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            status = re.match(r"Tunnel connection failed: (\d{3})", str(error))
            raise ProxyError(f"the proxy {name}:{own} " + (f"refused the tunnel to {host}:{port} with status {status[1]}" + (
                ". It needs a correct proxy_auth_ref in the operator policy" if status[1] == "407" else "") if status else "gave no tunnel")) from None
        return connection

    def send_now(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        """send() for code without an event loop."""
        try:
            connection = self._connect(req, secret, timeout_s)
        except ProxyError as error:
            return Response("", "none", None, str(error))
        except OSError as error:
            return Response("", "none", None, f"{type(error).__name__}: no connection")
        parts = urlsplit(req.target)
        query = "&".join(filter(None, [parts.query, urlencode(req.args.get("query") or {}, doseq=True)]))  # type: ignore[arg-type]
        headers = self._fixed | {"Idempotency-Key": external_key, "Accept": "application/json"}
        body = None
        if "json" in req.args:
            body, headers["Content-Type"] = json.dumps(req.args["json"]).encode(), "application/json"
        elif "form" in req.args:
            body, headers["Content-Type"] = urlencode(req.args["form"], doseq=True).encode(), "application/x-www-form-urlencoded"  # type: ignore[arg-type]
        if secret and self._header:
            headers[self._header] = secret
        elif secret:
            headers["Authorization"] = secret if " " in secret else f"Bearer {secret}"
        try:
            connection.request(req.op, (parts.path or "/") + (f"?{query}" if query else ""), body, headers)
            reply = connection.getresponse()
            raw = reply.read(MAX_BODY + 1)
        except (OSError, http.client.HTTPException) as error:
            return Response("", "unknown", None, f"{type(error).__name__}: no response")
        finally:
            connection.close()
        if reply.status < 300:
            if len(raw) > MAX_BODY:  # a part of the data must not look like all of it
                return Response("", "unknown", None, f"HTTP {reply.status} with more than {MAX_BODY >> 20} MiB. Ask for less, for example with a limit or a page")
            media = (reply.headers.get("Content-Type") or "no content type").partition(";")[0].strip().lower()
            if raw and self._expected and media != self._expected:  # without a status: a read with a status counts as answered
                return Response("", "unknown", None, f"HTTP {reply.status} with {media}, expected {self._expected}")
            return Response("", "applied", reply.status, _decode(raw))
        rejected = reply.status < 500 and reply.status not in AMBIGUOUS
        return Response("", "none" if rejected else "unknown", reply.status, _decode(raw[:MAX_BODY]))


def _decode(raw: bytes) -> Json:
    try:
        value: Json = json.loads(raw) if raw else None
        return value
    except (ValueError, RecursionError):  # a deep value is not useful, and the effect of the request must stay known
        return raw.decode(errors="replace")
