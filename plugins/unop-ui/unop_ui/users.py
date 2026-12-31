"""Who sends a request to a server, and the sessions that a person can end. Two optional plugins have the rules: access:users and access:sessions."""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit

from unop import plugins
from unop.defaults.secrets import LocalSecretProvider

LOGIN_S = 600
LEASE_S = 28800  # of a laptop, if it asks for no time
LONGEST_S = 604800  # the default of session_max_s
SESSIONS = "/api/sessions"
# The address of each action of a page. A name that is not here is an action of a panel.
ADDRESS = {"run": "/api/runs", "dry-run": "/api/runs", "create": "/api/workflows", "approve": "/api/approvals/x", "kill-all": "/api/kill-all", "rearm": "/api/rearm", "plugins": "/api/plugins/toggle",
           "revoke-user": f"{SESSIONS}/revoke-user/x", "revoke-all": f"{SESSIONS}/revoke-all",
           **{action: f"/api/runs/x/{action}" for action in ("resume", "settle", "pause", "steer", "replay", "fork", "rollback", "kill")}}


class UsersError(Exception):
    """[users] or [access] is present, but its plugin is absent or refuses the table."""


class Denied(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def load(token: str, users: Mapping[str, Any], label: str, access: Mapping[str, Any] | None = None) -> Any:
    """None without [users] and [access]. A server with one of them and without the plugin must not start."""
    if not users and not access:
        return None
    if "access:users" not in plugins.discover():
        raise UsersError("[users] and [access] need a plugin that provides access:users. The package unop-access is one")
    try:
        return plugins.load("access:users")(token, users, label, *([access] if access else []))
    except Exception as error:
        raise UsersError(str(error)) from error


def _ask[T](call: Callable[..., T], *arguments: Any) -> T:
    """An error with a status is an answer for the client."""
    try:
        return call(*arguments)
    except Exception as error:
        if isinstance(status := getattr(error, "status", None), int):
            raise Denied(status, str(error)) from None
        raise


def _scraper(ref: str, others: set[str]) -> str:
    try:
        value = LocalSecretProvider().resolve(ref, origin="unop-metrics://").strip()
    except (LookupError, OSError, ValueError):
        raise UsersError("metrics_token_ref is not available. Use env://NAME or file:///path") from None
    if len(value) < 32 or value in others:
        raise UsersError("metrics_token_ref needs 32 characters or more, and a different token than each user")
    return value


def cookie(handler: Any, name: str) -> str:
    try:
        found = SimpleCookie(handler.headers.get("Cookie") or "").get(name)
    except CookieError:
        return ""
    return found.value if found else ""


def page(access: Any, who: Any, signed_in: bool, panels: list[dict[str, Any]]) -> dict[str, Any]:
    """The answer of GET /api/ui. A page offers only the actions that its user has. This is no protection: identify() is."""
    if access is None:
        return {"panels": panels, "sign_out": signed_in}

    def may(action: str, panel: str = "x") -> bool:
        return bool(access.permits(who, "POST", ADDRESS.get(action, f"/api/panels/{panel}/{action}")))

    return {"panels": [panel | {"actions": [action for action in panel["actions"] if may(action, panel["name"])]} for panel in panels],
            "user": {"name": who.name, "can": [action for action in ADDRESS if may(action)]}, "sign_out": signed_in}


class Owner(NamedTuple):
    """The one user of a server without [users]."""
    name: str = "admin"
    roles: tuple[str, ...] = ("admin",)


class Caller(NamedTuple):
    who: Any
    session: Any = None  # the lease or the browser session of this request. None: a token, or a proxy


def _device(agent: str) -> str:
    """A label for a browser. The text of the client is not in it."""
    names = {"Edg": "Edge", "Firefox": "Firefox", "Chrome": "Chrome", "Safari": "Safari"}
    systems = {"iPhone": "iPhone", "iPad": "iPad", "Android": "Android", "Windows": "Windows", "Mac OS X": "macOS", "Linux": "Linux"}
    name, system = (next((label for key, label in table.items() if key in agent), "") for table in (names, systems))
    return f"{name or 'Browser'}{' on ' + system if system else ''}"


class Gate:
    """The sign-in of one server. The daemon and the hub use the same one."""

    def __init__(self, token: str, users: Mapping[str, Any], label: str, access: Mapping[str, Any], *, path: Path, longest: int = LONGEST_S, metrics_ref: str = "") -> None:
        self.access = load(token, users, label, access)
        self.name = ""  # of the cookie. The server sets it, because it has the port
        self.longest = longest
        self._token, self._label = token, label
        self._scraper = ""
        if metrics_ref:
            self._scraper = _scraper(metrics_ref, self.secrets())
        self._store: Any = None
        self._alone = secrets.token_hex(32)  # the cookie of a server without a store. A sign-out makes a new one
        if (self.access is None or hasattr(self.access, "recall")) and "access:sessions" in plugins.discover():
            try:
                self._store = plugins.load("access:sessions")(path)
            except Exception as error:  # without its list, a server cannot know which sessions ended
                raise UsersError(f"{path}: {error}") from error

    def secrets(self) -> set[str]:
        return {self._token} | (self.access.secrets() if self.access else set()) | ({self._scraper} if self._scraper else set())

    def close(self) -> None:
        if self._store:
            self._store.close()

    # Who it is.

    def _known(self, value: str) -> Any:
        """The user of a token of the server, of [users], or of the identity provider. A lease is none of them."""
        if self.access:
            return _ask(self.access.by_token, value)
        return Owner() if hmac.compare_digest(value.encode(errors="replace"), self._token.encode()) else None

    def _recall(self, name: str, roles: tuple[str, ...]) -> tuple[Any, str, int] | None:
        """The user, the digest of the credential, and the maximum life of a session."""
        found = self.access.recall(name, roles) if self.access else (Owner(), "", None) if (name, roles) == Owner() else None
        if found is None:
            return None
        who, proof, longest = found
        return who, hashlib.sha256(json.dumps([self._token, self._label, name, roles, proof]).encode()).hexdigest(), min(self.longest, longest or self.longest)

    def _session(self, value: str, kind: str) -> Caller | None:
        """A session counts only for its own kind: a stolen cookie is no bearer token. Without an answer of the store, nobody comes in."""
        if self._store is None or not value:
            return None
        try:
            session = self._store.find(value, kind)
        except sqlite3.Error:
            raise Denied(503, "the list of sessions is not available") from None
        known = self._recall(session.user, session.roles) if session else None
        return Caller(known[0], session) if known and hmac.compare_digest(known[1], session.basis) else None

    def _by_cookie(self, value: str) -> Caller | None:
        if self._store:
            return self._session(value, "browser")
        if self.access:
            who = _ask(self.access.by_cookie, value)
            return Caller(who) if who else None
        return Caller(Owner()) if hmac.compare_digest(value.encode(errors="replace"), self._alone.encode()) else None

    def identify(self, handler: Any) -> Caller:
        """The user of a request who has the right to send it. A bearer token wins, then a trusted proxy, then the cookie."""
        scheme, _, value = (handler.headers.get("Authorization") or "").partition(" ")
        caller = None
        if scheme.lower() == "bearer" and (value := value.strip()):
            caller = self._session(value, "remote_cli")
            if caller is None and (who := self._known(value)):
                caller = Caller(who)
        if caller is None:
            by_proxy = getattr(self.access, "by_proxy", None)
            who = _ask(by_proxy, handler.client_address[0], handler.headers) if by_proxy else None
            caller = Caller(who) if who else self._by_cookie(cookie(handler, self.name))
            if caller is None:
                raise Denied(401, "sign in at /login, or send the bearer token")
            if handler.command != "GET" and not handler.headers.get("Origin"):
                raise Denied(403, "a request without a bearer token needs an Origin header")
        path = urlsplit(handler.path).path
        # Each user can end the own sessions. answer() looks at the owner and at the right of an admin.
        method = "GET" if path == SESSIONS or path.startswith(f"{SESSIONS}/") else handler.command
        if self.access and not self.access.permits(caller.who, method, path):
            raise Denied(403, f"the user {caller.who.name} cannot do this")
        return caller

    def scrapes(self, handler: Any) -> bool:
        """True for the token of metrics_token_ref. It opens GET /metrics and no other address."""
        scheme, _, value = (handler.headers.get("Authorization") or "").partition(" ")
        return bool(self._scraper) and scheme.lower() == "bearer" and hmac.compare_digest(value.strip().encode(errors="replace"), self._scraper.encode())

    def laptops(self) -> int | None:
        """The number of leases that are active now. None: this server keeps no sessions."""
        try:
            return None if self._store is None else sum(item.kind == "remote_cli" and not item.revoked_at and item.expires_at > time.time() for item in self._store.listing(None))
        except sqlite3.Error:
            return None

    def ended(self, caller: Caller, handler: Any) -> bool:
        """For a long answer: is the session of this request over?"""
        if caller.session is None:
            return False
        value = cookie(handler, self.name) if caller.session.kind == "browser" else handler.headers["Authorization"].partition(" ")[2].strip()
        try:
            return self._session(value, caller.session.kind) is None
        except Denied:
            return True

    def user(self, caller: Caller) -> Any:
        """None on a server without users."""
        return caller.who if self.access else None

    def page(self, caller: Caller, handler: Any, panels: list[dict[str, Any]]) -> dict[str, Any]:
        return page(self.access, self.user(caller), bool(cookie(handler, self.name)), panels) | {"sessions": self._store is not None}

    # Sign in and sign out.

    def _mint(self, who: Any, label: str, kind: str, seconds: int | None, parent: Any = None) -> tuple[str, Any]:
        known = self._recall(who.name, tuple(who.roles))
        if known is None:
            raise Denied(403, f"the user {who.name} cannot have a session")
        _, basis, longest = known
        try:
            found: tuple[str, Any] = self._store.mint(who.name, who.roles, label=label, kind=kind, seconds=min(seconds or longest, longest), basis=basis, parent=parent)
        except LookupError as error:
            raise Denied(401, str(error)) from None
        except sqlite3.Error:
            raise Denied(503, "the list of sessions is not available") from None
        return found

    def _open(self, handler: Any, who: Any) -> str:
        return self._mint(who, _device(handler.headers.get("User-Agent") or ""), "browser", None)[0]

    def sign_in(self, handler: Any, value: Any) -> None:
        """POST /login: a token becomes a cookie."""
        value = value.strip() if isinstance(value, str) else ""
        who = self._known(value)
        if who is None:
            raise Denied(401, "the token is not correct")
        found = self._open(handler, who) if self._store else self.access.cookie(value) if self.access else self._alone
        handler._json({"ok": True}, Set_Cookie=f"{self.name}={found}; HttpOnly; SameSite=Strict; Path=/" + ("; Secure" if handler.headers["Origin"].startswith("https:") else ""))

    def sign_out(self, handler: Any) -> None:
        """POST /logout: the session ends on the server, and the browser forgets the cookie."""
        if not handler.headers.get("Origin"):
            raise Denied(403, "an Origin header is necessary")
        caller = self._by_cookie(cookie(handler, self.name))
        if caller and caller.session:
            self._revoke(caller.who.name, session_id=caller.session.session_id)
        elif caller and self.access is None:
            self._alone = secrets.token_hex(32)
        handler._json({"ok": True}, Set_Cookie=f"{self.name}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")

    def single_sign_on(self, handler: Any) -> None:
        """GET /login/options, /login/start, and /login/callback. The first is for the page: does the server have a different sign-in?"""
        url, on = urlsplit(handler.path), bool(getattr(self.access, "sso", False))
        if url.path == "/login/options":
            return handler._json({"sso": on, "users": self.access is not None})  # type: ignore[no-any-return]
        if on and url.path == "/login/start":
            location, value = _ask(self.access.start)
            target, rest = f"{self.name}_login", f"SameSite=Lax; Max-Age={LOGIN_S}"  # the provider sends the browser back: Strict would hide the cookie
        elif on and url.path == "/login/callback":
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            location, value = "/", _ask(self.access.finish, query, cookie(handler, f"{self.name}_login"))
            if self._store:
                value = self._open(handler, _ask(self.access.by_cookie, value))
            target, rest = self.name, "SameSite=Strict"
        else:
            raise LookupError("this server has no identity provider" if url.path in ("/login/start", "/login/callback") else "no such address")
        handler._send(b"", "text/plain; charset=utf-8", 303, Location=location,
                      Set_Cookie=f"{target}={value}; HttpOnly; {rest}; Path=/" + ("; Secure" if getattr(self.access, "secure", True) else ""))

    # The sessions.

    def _revoke(self, by: str, **which: str) -> int:
        try:
            return int(self._store.revoke(by, **which))
        except sqlite3.Error:
            raise Denied(503, "the session did NOT end: the list of sessions is not available") from None

    def answer(self, caller: Caller, method: str, path: str, body: Mapping[str, Any]) -> tuple[int, Any]:
        """The addresses below /api/sessions."""
        if self._store is None:
            raise LookupError("this server keeps no sessions. Install the package unop-access on it")
        name = caller.who.name
        admin = self.access is None or bool(self.access.permits(caller.who, "POST", ADDRESS["revoke-all"]))
        match method, *path.split("/")[1:]:
            case "GET", "api", "sessions":
                try:
                    return 200, [self._row(item, caller) for item in self._store.listing(None if admin else name)]
                except sqlite3.Error:
                    raise Denied(503, "the list of sessions is not available") from None
            case "POST", "api", "sessions":
                return self._lease(caller, body)
            case "DELETE", "api", "sessions", session_id:
                try:
                    found = self._store.get(session_id)
                except sqlite3.Error:
                    raise Denied(503, "the list of sessions is not available") from None
                if found is None and admin:
                    raise LookupError("no such session")
                if found is None or not admin and found.user != name:  # one answer: it does not show which IDs exist
                    raise Denied(403, f"the user {name} has no such session")
                return 200, {"revoked": self._revoke(name, session_id=session_id)}
            case "POST", "api", "sessions", "revoke-user", user:
                self._admin(admin, name)
                return 200, {"revoked": self._revoke(name, user=unquote(user))}
            case "POST", "api", "sessions", "revoke-all":
                self._admin(admin, name)
                return 200, {"revoked": self._revoke(name)}
        raise LookupError("no such address")

    @staticmethod
    def _admin(admin: bool, name: str) -> None:
        if not admin:
            raise Denied(403, f"the user {name} cannot do this")

    def _lease(self, caller: Caller, body: Mapping[str, Any]) -> tuple[int, Any]:
        """A lease cannot make a lease: a stolen one would live on after its end."""
        if caller.session and caller.session.kind == "remote_cli":
            raise Denied(403, "a lease cannot make a different lease. Send your own token")
        label, seconds = body.get("label"), body.get("ttl_s", min(LEASE_S, self.longest))
        if not isinstance(label, str) or not re.fullmatch(r"\S(?:.{0,62}\S)?", label) or not label.isprintable():
            raise Denied(400, "label must be a name of 1 to 64 characters for the computer")
        if type(seconds) is not int or not 60 <= seconds <= self.longest:
            raise Denied(400, f"ttl_s must be a number of seconds from 60 to {self.longest}")
        token, session = self._mint(caller.who, label, "remote_cli", seconds, caller.session)
        return 201, self._row(session, caller) | {"token": token}

    @staticmethod
    def _row(session: Any, caller: Caller) -> dict[str, Any]:
        """One session for the client, without the digests."""
        row = {key: getattr(session, key) for key in ("session_id", "user", "roles", "label", "kind", "issued_at", "expires_at", "last_seen_at", "revoked_at", "revoked_by")}
        return row | {"roles": list(session.roles), "current": bool(caller.session and caller.session.session_id == session.session_id)}
