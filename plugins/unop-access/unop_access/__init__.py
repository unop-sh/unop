"""access:users: users and roles for unop-daemon and unop-hub.

The servers know no roles. They ask this plugin who has a token, and if that user can send a request.
"""

import hashlib
import hmac
import re
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, ValidationError
from unop.defaults.secrets import LocalSecretProvider

type Role = Literal["viewer", "operator", "approver", "admin"]
type Need = Literal["read", "run", "approve", "admin"]

MIN_TOKEN = 32
CAN: Mapping[Role, frozenset[Need]] = {
    "viewer": frozenset({"read"}), "operator": frozenset({"read", "run"}), "approver": frozenset({"read", "approve"}),
    "admin": frozenset({"read", "run", "approve", "admin"})}
RUN = re.compile(r"/runs(?:/[^/]+/(?:resume|settle|pause|steer|replay|fork))?")
APPROVE = re.compile(r"/approvals/[^/]+")
PLACE = re.compile(r"/api(?:/nodes/[^/]+)?(?:/workspaces/[^/]+)?(?=/)")


class AccessError(Exception):
    """A user table is not safe or not valid."""


class User(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token_ref: str
    role: Role


class Identity(NamedTuple):
    name: str
    roles: tuple[Role, ...]


def need(method: str, path: str) -> Need:
    """The right that a request needs. A POST that is not in the lists needs an admin."""
    if method == "GET":
        return "read"
    place = PLACE.match(path)
    action = path[place.end():] if place else ""
    return "run" if RUN.fullmatch(action) else "approve" if APPROVE.fullmatch(action) else "admin"


def permits(role: Role, method: str, path: str) -> bool:
    return need(method, path) in CAN[role]


class Access:
    """Find the user of a token or of a cookie. The token of the server itself is the user 'admin'."""

    def __init__(self, token: str, users: Mapping[str, Any], label: str, access: Mapping[str, Any] | None = None) -> None:
        tokens = {"admin": (token, Identity("admin", ("admin",)))}
        for name, table in users.items():
            try:
                user = User.model_validate(table)
            except ValidationError as error:
                first = error.errors()[0]
                raise AccessError(f"user {name}: {'.'.join(map(str, first['loc']))}: {first['msg']}") from None
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name, re.A) or name == "admin":
                raise AccessError(f"user {name!r}: use lowercase letters, digits, ., - and _. The name admin is for the token of the server")
            try:
                value = LocalSecretProvider().resolve(user.token_ref, origin="unop-access://user").strip()
            except (LookupError, OSError, ValueError):
                raise AccessError(f"user {name}: {user.token_ref} is not available. Use env://NAME or file:///path") from None
            if len(value) < MIN_TOKEN:
                raise AccessError(f"user {name}: the token must have {MIN_TOKEN} characters or more")
            if other := next((key for key, (known, _) in tokens.items() if hmac.compare_digest(known.encode(), value.encode())), None):
                raise AccessError(f"the users {other} and {name} have the same token")
            tokens[name] = value, Identity(name, (user.role,))
        self._tokens = list(tokens.values())
        self._label = label.encode()
        self._oidc: Any = None
        self._proxy: Any = None
        if access:
            self._connect(token, access)
        self.sso = self._oidc is not None  # the page shows the button
        self.secure = bool(self._oidc and self._oidc.table.redirect_uri.startswith("https:"))

    def _connect(self, token: str, access: Mapping[str, Any]) -> None:
        try:
            from . import sso
        except ImportError:
            raise AccessError('[access] needs more packages: uv pip install "unop-plugins[access]"') from None
        try:
            tables = sso.Tables.model_validate(access)
            self._oidc = sso.Oidc(tables.oidc, hmac.new(token.encode(), self._label, hashlib.sha256).digest()) if tables.oidc else None
            self._proxy = sso.Proxy(tables.proxy) if tables.proxy else None
        except ValidationError as error:
            first = error.errors()[0]
            raise AccessError(f"access.{'.'.join(map(str, first['loc']))}: {first['msg']}") from None
        except (LookupError, OSError, ValueError) as error:
            raise AccessError(f"access: {error}") from None

    def permits(self, who: Identity, method: str, path: str) -> bool:
        return any(permits(role, method, path) for role in who.roles)

    def recall(self, name: str, roles: tuple[str, ...]) -> tuple[Identity, str, int | None] | None:
        """For a session: the user again, a text that changes with the credential, and the maximum life. None: this user, role, or sign-in is gone."""
        who = Identity(name, roles)  # type: ignore[arg-type]
        if name.startswith("oidc:"):
            return (who, self._oidc.proof, self._oidc.table.session_s) if self._oidc else None
        if name.startswith("proxy:"):
            return (who, self._proxy.table.model_dump_json(), None) if self._proxy else None
        return next(((who, self.cookie(token), None) for token, identity in self._tokens if identity == who), None)

    def cookie(self, token: str) -> str:
        return hmac.new(token.encode(), self._label, hashlib.sha256).hexdigest()

    def secrets(self) -> set[str]:
        """The values that no answer can contain."""
        return {value for token, _ in self._tokens for value in (token, self.cookie(token))}

    def by_token(self, value: str) -> Identity | None:
        if found := self._find(value, [(token, identity) for token, identity in self._tokens]):
            return found
        return Identity(*self._oidc.bearer(value)) if self._oidc and value.count(".") == 2 else None

    def by_cookie(self, value: str) -> Identity | None:
        if found := self._find(value, [(self.cookie(token), identity) for token, identity in self._tokens]):
            return found
        return Identity(*found) if self._oidc and (found := self._oidc.session(value)) else None

    def by_proxy(self, address: str, headers: Any) -> Identity | None:
        return Identity(*found) if self._proxy and (found := self._proxy.person(address, headers)) else None

    def start(self) -> tuple[str, str]:
        """The address of the identity provider, and a value that the browser keeps until finish()."""
        found: tuple[str, str] = self._oidc.start()
        return found

    def finish(self, query: Mapping[str, str], value: str) -> str:
        """The value of the session cookie."""
        return str(self._oidc.finish(query, value))

    @staticmethod
    def _find(value: str, known: list[tuple[str, Identity]]) -> Identity | None:
        """Compare with each value, so that the time does not show the position."""
        found = [identity for secret, identity in known if hmac.compare_digest(secret.encode(), value.encode(errors="replace"))]
        return found[0] if found else None
