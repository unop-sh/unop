"""Sign-in with OpenID Connect, and identity headers from a trusted proxy. Both are off until [access.oidc] or [access.proxy] is present."""

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import jwt
from pydantic import BaseModel, ConfigDict, Field
from unop.contracts import BlockedRequest, Request
from unop.defaults import oauth
from unop.defaults.http import HttpDriver
from unop.defaults.secrets import LocalSecretProvider

type Role = Literal["viewer", "operator", "approver", "admin"]

ALGORITHMS = ["RS256", "ES256"]
KEYS_S = 3600  # read the keys of the provider again after this time
RETRY_S = 10  # a token with an unknown key, or a provider without an answer, causes one request in this time
LOGIN_S = 600
SKEW_S = 30
TIMEOUT_S = 10
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+|:='-]{0,250}")


class Denied(Exception):
    """The server answers with this status. The text has no token."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Rules(Strict):
    roles: dict[str, Role] = {}  # group -> role. "*" is each person who signed in
    users: dict[str, Role] = {}  # name -> role

    def of(self, name: str, groups: Iterable[str]) -> tuple[Role, ...]:
        found = [self.roles.get("*"), self.users.get(name), *(self.roles.get(group) for group in groups if group != "*")]
        return tuple(sorted({role for role in found if role}))


class OidcTable(Rules):
    issuer: str
    client_id: str = Field(min_length=1)
    client_secret_ref: str = ""  # empty: a public client. PKCE is always on
    client_auth: Literal["post", "basic"] = "post"
    redirect_uri: str  # https://<this server>/login/callback
    scope: str = "openid email profile"
    audiences: list[str] = []  # for bearer tokens of the API. Default: client_id
    name_claim: str = "email"
    groups_claim: str = "groups"  # a.b is b in a
    session_s: int = Field(default=28800, ge=60, le=604800)
    allow_private_network: bool = False


class ProxyTable(Rules):
    networks: list[str] = Field(min_length=1)
    user_header: str = Field(default="X-Forwarded-User", pattern=r"^[A-Za-z0-9-]+$")
    groups_header: str = Field(default="X-Forwarded-Groups", pattern=r"^[A-Za-z0-9-]+$")


class Tables(Strict):
    oidc: OidcTable | None = None
    proxy: ProxyTable | None = None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _safe(url: Any, name: str) -> str:
    parts = urlsplit(url if isinstance(url, str) else "")
    if not parts.hostname or parts.username or parts.fragment or not (parts.scheme == "https" or parts.scheme == "http" and parts.hostname in oauth.LOOPBACK):
        raise ValueError(f"{name} must be an https address")
    return str(url)


def _claim(claims: Mapping[str, Any], name: str) -> Any:
    if name in claims:  # some providers use an address as the name of a claim
        return claims[name]
    value: Any = claims
    for part in name.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


class Oidc:
    def __init__(self, table: OidcTable, key: bytes) -> None:
        self.table = table
        for name in ("issuer", "redirect_uri"):
            _safe(getattr(table, name), name)
        if urlsplit(table.redirect_uri).path != "/login/callback":
            raise ValueError("redirect_uri must end with /login/callback")
        if table.client_secret_ref:
            LocalSecretProvider().resolve(table.client_secret_ref, origin="")  # an absent secret stops the start
        # A change of the table ends each session.
        self._key = hmac.new(key, b"oidc/" + table.model_dump_json().encode(), hashlib.sha256).digest()
        self.proof = self._derive("sessions", "")
        self._lock = threading.Lock()
        self._settings: dict[str, str] = {}
        self._keys: list[jwt.PyJWK] = []
        self._read_at = self._tried_at = -float("inf")

    # The provider.

    def _get(self, url: str) -> dict[str, Any]:
        driver = HttpDriver(allow_private_network=self.table.allow_private_network or urlsplit(url).hostname in oauth.LOOPBACK)
        try:
            reply = driver.send_now(driver.canonicalize(Request("oidc", "GET", url, {})), None, secrets.token_hex(8), TIMEOUT_S)
        except BlockedRequest as error:
            raise Denied(503, f"{error}. For your own network, set allow_private_network in [access.oidc]") from None
        if reply.effect != "applied" or not isinstance(reply.body, dict):
            raise Denied(503, "the identity provider gave no usable answer")
        return reply.body

    def _provider(self, kid: str | None = None, *, need_key: bool = False) -> tuple[dict[str, str], list[jwt.PyJWK]]:
        """The settings and the keys. Read them again after a time, or if a key is unknown."""
        with self._lock:
            now = time.monotonic()
            unknown = need_key and not any(kid is None or key.key_id == kid for key in self._keys)
            if now - self._read_at > KEYS_S or unknown:
                if now - self._tried_at < RETRY_S:
                    if now - self._read_at > KEYS_S:
                        raise Denied(503, "the identity provider gave no usable answer. Try again in some seconds")
                    return self._settings, self._keys
                self._tried_at = now
                found = self._get(self.table.issuer.rstrip("/") + "/.well-known/openid-configuration")
                if found.get("issuer") != self.table.issuer:
                    raise Denied(503, "the identity provider names a different issuer")
                try:
                    settings = {name: _safe(found.get(name), name) for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")}
                except ValueError as error:
                    raise Denied(503, f"identity provider: {error}") from None
                self._keys, self._settings, self._read_at = self._parse(self._get(settings["jwks_uri"])), settings, now
            return self._settings, self._keys

    @staticmethod
    def _parse(body: Mapping[str, Any]) -> list[jwt.PyJWK]:
        found = []
        for item in body["keys"] if isinstance(body.get("keys"), list) else []:
            # The key type gives the algorithm. The header of a token cannot change it.
            wanted = {"RSA None": "RS256", "EC P-256": "ES256"}.get(f"{item.get('kty')} {item.get('crv')}") if isinstance(item, dict) else None
            if wanted is None or item.get("use", "sig") != "sig" or item.get("alg", wanted) != wanted:
                continue
            try:
                key = jwt.PyJWK(item, algorithm=wanted)
            except jwt.PyJWTError:
                continue
            if wanted == "ES256" or key.key.key_size >= 2048:
                found.append(key)
        return found

    def _verify(self, token: str, audience: Sequence[str]) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            _, keys = self._provider(kid, need_key=True)
            fit = [key for key in keys if (kid is None or key.key_id == kid) and key.algorithm_name == header.get("alg")]
            if len(fit) != 1:
                raise Denied(401, "the token has no known key")
            claims: dict[str, Any] = jwt.decode(token, fit[0], algorithms=ALGORITHMS, issuer=self.table.issuer, audience=list(audience), leeway=SKEW_S,
                                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except (jwt.PyJWTError, ValueError, TypeError) as error:
            raise Denied(401, f"the token is not valid: {type(error).__name__}") from None
        return claims

    def _person(self, claims: Mapping[str, Any]) -> tuple[str, tuple[Role, ...]]:
        """An address that the provider did not verify is not a name. Then the subject is the name."""
        value = _claim(claims, self.table.name_claim)
        if not isinstance(value, str) or not value or self.table.name_claim == "email" and claims.get("email_verified") is not True:
            value = claims["sub"]
        elif self.table.name_claim == "email":
            value = value.lower()
        if not NAME.fullmatch(value):
            raise Denied(401, "the name in the token has characters that are not permitted")
        groups = _claim(claims, self.table.groups_claim)
        groups = [groups] if isinstance(groups, str) else groups if isinstance(groups, list) else []
        return f"oidc:{value}", self.table.of(value, [group for group in groups if isinstance(group, str)])

    def bearer(self, token: str) -> tuple[str, tuple[Role, ...]]:
        return self._person(self._verify(token, self.table.audiences or [self.table.client_id]))

    # The sign-in on the page. The browser keeps one random value. All other values come from it and from the key of this server.

    def _derive(self, use: str, value: str) -> str:
        return _b64(hmac.new(self._key, f"{use}/{value}".encode(), hashlib.sha256).digest())

    def start(self) -> tuple[str, str]:
        value = f"{int(time.time())}.{secrets.token_urlsafe(32)}"
        url = self._provider()[0]["authorization_endpoint"]
        query = {"response_type": "code", "client_id": self.table.client_id, "redirect_uri": self.table.redirect_uri, "scope": self.table.scope,
                 "state": self._derive("state", value), "nonce": self._derive("nonce", value),
                 "code_challenge": _b64(hashlib.sha256(self._derive("verifier", value).encode()).digest()), "code_challenge_method": "S256"}
        return url + ("&" if urlsplit(url).query else "?") + urlencode(query), value

    def finish(self, query: Mapping[str, str], value: str) -> str:
        """Exchange the code. Return the value of the session cookie."""
        age = time.time() - int(value.split(".")[0]) if re.fullmatch(r"\d{1,12}\.[\w-]{43}", value, re.A) else -1
        if not 0 <= age <= LOGIN_S or not hmac.compare_digest(self._derive("state", value).encode(), query.get("state", "").encode()):
            raise Denied(401, "this sign-in is not valid or too old. Start again at /login")
        if not query.get("code"):
            code = query.get("error", "")
            raise Denied(401, f"the identity provider refused the sign-in: {code if re.fullmatch(r'[\w.-]{1,60}', code, re.A) else 'no reason'}")
        record = {"client_id": self.table.client_id, "client_secret_ref": self.table.client_secret_ref, "client_auth": self.table.client_auth,
                  "allow_private_network": self.table.allow_private_network}
        try:
            reply = oauth.post(record, self._provider()[0]["token_endpoint"], {
                "grant_type": "authorization_code", "code": query["code"], "redirect_uri": self.table.redirect_uri, "code_verifier": self._derive("verifier", value)})
        except LookupError as error:
            raise Denied(503, str(error)) from None
        token = reply.body.get("id_token") if isinstance(reply.body, dict) else None
        if reply.effect != "applied" or not isinstance(token, str):
            raise Denied(401, "the identity provider gave no ID token")
        claims = self._verify(token, [self.table.client_id])
        if not hmac.compare_digest(str(claims.get("nonce")).encode(), self._derive("nonce", value).encode()) or claims.get("azp", self.table.client_id) != self.table.client_id:
            raise Denied(401, "the ID token is not for this sign-in")
        name, roles = self._person(claims)
        if not roles:
            raise Denied(403, f"the user {name} has no role here")
        body = _b64(json.dumps([name, roles, int(time.time()) + self.table.session_s]).encode())
        return f"{body}.{self._derive('session', body)}"

    def session(self, cookie: str) -> tuple[str, tuple[Role, ...]] | None:
        body, _, proof = cookie.partition(".")
        if not hmac.compare_digest(proof.encode(errors="replace"), self._derive("session", body.encode(errors="replace").decode()).encode()):
            return None
        name, roles, end = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return (name, tuple(roles)) if end > time.time() else None


class Proxy:
    def __init__(self, table: ProxyTable) -> None:
        self.table = table
        self._networks = [ipaddress.ip_network(text) for text in table.networks]
        if any(network.prefixlen == 0 for network in self._networks):
            raise ValueError("networks must not have each address of the internet")

    def person(self, address: str, headers: Any) -> tuple[str, tuple[Role, ...]] | None:
        """None if the request did not come from the proxy. Then its headers have no effect."""
        source: Any = ipaddress.ip_address(address.partition("%")[0])
        source = getattr(source, "ipv4_mapped", None) or source
        if not any(source in network for network in self._networks):
            return None
        names, groups = (headers.get_all(name) or [] for name in (self.table.user_header, self.table.groups_header))
        if not names:
            return None
        if len(names) > 1 or len(groups) > 1:  # the proxy did not replace the header of the client
            raise Denied(401, "an identity header is present two times")
        if not NAME.fullmatch(name := names[0].strip()):
            raise Denied(401, "the name in the identity header has characters that are not permitted")
        return f"proxy:{name}", self.table.of(name, [group.strip() for group in "".join(groups).split(",")])
