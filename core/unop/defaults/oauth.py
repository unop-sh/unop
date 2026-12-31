"""oauth://<profile>: OAuth 2.0 with PKCE (RFC 6749, 7636) and a loopback redirect (RFC 8252).

'unop oauth login' writes ~/.config/unop/oauth/<profile>.json, mode 0600. A run reads the access token from it, and renews it before it expires.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit

from .. import locks, plugins, policy
from ..contracts import BlockedRequest, Json, Request, Response
from ..policy import origin as origin_of
from .http import HttpDriver

EARLY_S = 60  # renew this long before the end
TIMEOUT_S = 30
LOGIN_S = 300
LOOPBACK = ("127.0.0.1", "localhost", "::1")
KEPT = ("auth_url", "token_url", "revoke_url", "client_id", "client_secret_ref", "client_auth", "scope", "redirect", "origins", "allow_private_network")

type Record = dict[str, Any]


class OAuthError(LookupError):
    """The text has no token and no text of the server, except its error code."""


def presets() -> Mapping[str, Mapping[str, str]]:
    """The presets of all plugins oauth_presets:<name>. Core has none. Two plugins with one name are an error: the secret goes to that address."""
    found: dict[str, Mapping[str, str]] = {}
    try:
        for name in sorted(name for name in plugins.discover() if name.startswith("oauth_presets:")):
            more = plugins.load(name)()
            if twice := found.keys() & more.keys():
                raise OAuthError(f"two plugins have the preset {min(twice)}. Remove one of them")
            found |= more
    except plugins.PluginError as error:
        raise OAuthError(str(error)) from error
    return found


def preset(name: str) -> dict[str, str]:
    """The settings for login."""
    if name not in (known := presets()):
        raise OAuthError(f"no preset {name}. " + (f"Known: {', '.join(known)}" if known else "Install the package unop-oauth-presets")
                         + ", or give --auth-url and --token-url")
    return {"auth_url": known[name]["auth_url"], "token_url": known[name]["token_url"], "scope": known[name]["default_scopes"]}


def _folder() -> Path:
    return Path.home() / ".config/unop/oauth"


def _file(profile: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", profile, re.A):
        raise OAuthError("a profile name has lowercase letters, digits, and -")
    return _folder() / f"{profile}.json"


def profiles() -> list[str]:
    return sorted(file.stem for file in _folder().glob("*.json"))


def read(profile: str) -> Record:
    file = _file(profile)
    try:
        if sys.platform != "win32" and file.stat().st_mode & 0o077:
            raise OAuthError(f"other users can read {file}. Use chmod 600, or log in again")
        record: Record = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise OAuthError(f"no OAuth profile {profile}. In a terminal: unop oauth login {profile}") from None
    except ValueError:
        raise OAuthError(f"{file} is damaged. Log in again") from None
    return record


def known(profile: str) -> list[str]:
    """The values that a redactor must know. This sends nothing."""
    try:
        record = read(profile)
    except (OSError, OAuthError):
        return []
    return [value for key in ("access_token", "refresh_token") if (value := record.get(key))]


def _write(profile: str, record: Record) -> None:
    """Replace the file in one step. A crash keeps the old file or the new file."""
    file = _file(profile)
    part = file.with_suffix(f".{secrets.token_hex(4)}.part")
    try:
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
            json.dump(record, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(part, file)
    finally:
        part.unlink(missing_ok=True)


def _prepare() -> None:
    _folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    _folder().chmod(0o700)


def _check(url: str, name: str) -> None:
    try:
        scheme, host, _ = origin_of(url)
    except ValueError:
        raise OAuthError(f"{name} is not a URL") from None
    if scheme != "https" and host not in LOOPBACK:
        raise OAuthError(f"{name} must be an https address")


def post(record: Record, url: str, form: dict[str, Json]) -> Response:
    """Send the client and the form. The secret of the client is read now, and it is not in the file of the profile."""
    from .secrets import LocalSecretProvider

    _check(url, "the address of the server")
    basic = None
    secret = LocalSecretProvider().resolve(record["client_secret_ref"], origin="") if record.get("client_secret_ref") else None
    if secret and record.get("client_auth") == "basic":
        basic = "Basic " + base64.b64encode(f"{quote_plus(record['client_id'])}:{quote_plus(secret)}".encode()).decode()
    else:
        form = {**form, "client_id": record["client_id"], **({"client_secret": secret} if secret else {})}
    private = bool(record.get("allow_private_network")) or urlsplit(url).hostname in LOOPBACK
    try:
        driver = HttpDriver(allow_private_network=private, proxy=policy.proxy(policy.load_operator_layers(policy.operator_policy_paths())))
    except policy.PolicyError as error:
        raise OAuthError(str(error)) from None
    try:
        return driver.send_now(driver.canonicalize(Request("oauth", "POST", url, {"form": form})), basic, secrets.token_hex(8), TIMEOUT_S)
    except BlockedRequest as error:
        raise OAuthError(f"{error}. For your own network, log in with --private-network") from None


def _token(record: Record, form: dict[str, Json]) -> Record:
    """Ask the token endpoint. Return the record with the new tokens."""
    reply = post(record, record["token_url"], form)
    body = reply.body if isinstance(reply.body, dict) else {}
    token, code = body.get("access_token"), str(body.get("error") or "")
    if reply.effect != "applied" or code or not isinstance(token, str) or not token:
        reason = code if re.fullmatch(r"[\w.-]{1,60}", code, re.A) else f"status {reply.status}" if reply.status else "no response"
        raise OAuthError(f"the token endpoint gave no token: {reason}")
    life = body.get("expires_in")
    seconds = float(life) if isinstance(life, (int, float, str)) and re.fullmatch(r"\d+(\.\d+)?", str(life)) else None
    refresh = body.get("refresh_token")
    return {**record, "access_token": token, "refresh_token": refresh if isinstance(refresh, str) and refresh else record.get("refresh_token"),
            "granted_scope": body.get("scope") if isinstance(body.get("scope"), str) else record.get("granted_scope"),
            "expires_at": time.time() + seconds if seconds else None}


def _fresh(record: Record) -> bool:
    return bool(record.get("access_token")) and (record.get("expires_at") is None or record["expires_at"] - EARLY_S > time.time())


def resolve(profile: str, *, origin: str) -> str:
    """Return an access token that is valid now. One process renews it. The others wait for that result."""
    record = read(profile)
    if record.get("origins") and origin not in record["origins"]:
        raise OAuthError(f"the OAuth profile {profile} is not for {origin or 'this use'}. It is for {', '.join(record['origins'])}")
    if not _fresh(record):
        with locks.held(_file(profile).with_suffix(".lock")):
            record = read(profile)
            if not _fresh(record):
                again = f"In a terminal: unop oauth login {profile}"
                if not record.get("refresh_token"):
                    raise OAuthError(f"the token of the OAuth profile {profile} is expired. {again}")
                try:
                    record = _token(record, {"grant_type": "refresh_token", "refresh_token": record["refresh_token"]})
                except OAuthError as error:
                    raise OAuthError(f"OAuth profile {profile}: {error}. {again}" if "invalid_grant" in str(error)
                                     else f"OAuth profile {profile}: {error}") from None
                _write(profile, record)
    return str(record["access_token"])


def _origin(text: str) -> str:
    try:
        return "{}://{}:{}".format(*origin_of(text))
    except ValueError:
        raise OAuthError(f"{text} is not an origin such as https://api.example.com") from None


def _listen(redirect: str) -> tuple[HTTPServer, str, dict[str, str]]:
    """Wait on a loopback address. A callback with a wrong state changes nothing."""
    parts = urlsplit(redirect)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or parts.query or parts.fragment or parts.username:
        raise OAuthError("--redirect must be an http address of this computer, such as http://127.0.0.1:8765/callback")
    found: dict[str, str] = {}
    path = parts.path or "/"

    class Callback(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args: Any) -> None: ...  # the line has the code

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            query = {name: values[0] for name, values in parse_qs(url.query).items()}
            right = url.path == path and hmac.compare_digest(query.get("state", "").encode(), found["state"].encode())
            if right and "result" not in found:
                found["result"] = "code" if query.get("code") else "error"
                found["value"] = query.get("code") or query.get("error", "")
            text = "The login is complete. You can close this page." if found.get("result") == "code" and right else (
                "The provider refused the login. Read the terminal." if right else "This is not the expected callback.")
            body = f"<!doctype html><meta charset=utf-8><title>unop</title><p>{escape(text)}</p>".encode()
            self.send_response(200 if right else 400)
            for name, value in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                                ("Referrer-Policy", "no-referrer"), ("Content-Security-Policy", "default-src 'none'")):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    class Server(HTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None: ...  # a broken browser connection is not an error

    try:
        server = Server(("127.0.0.1", parts.port or 0), Callback)  # shortcut: no IPv6. A browser also tries 127.0.0.1 for localhost
    except OSError as error:
        raise OAuthError(f"port {parts.port} is not free: {error.strerror}") from None
    return server, f"http://{parts.hostname}:{server.server_port}{path}", found


def login(profile: str, settings: Mapping[str, Any], show: Callable[[str], None], wait_s: float = LOGIN_S) -> Record:
    """Settings replace those of the earlier login of this profile. show gets the address for the browser."""
    file = _file(profile)
    try:
        old = json.loads(file.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        old = {}
    record: Record = {key: old[key] for key in KEPT if key in old} | {key: value for key, value in settings.items() if value is not None}
    for key in ("auth_url", "token_url", "client_id"):
        if not record.get(key):
            raise OAuthError(f"--{key.replace('_', '-')} is necessary" + ("" if key == "client_id" else ", or --preset"))
    if (ref := record.get("client_secret_ref")) and not ref.startswith(("env://", "file://")):
        raise OAuthError("--client-secret-ref must be env://NAME or file:///path. Do not give the value")
    for key in ("auth_url", "token_url", "revoke_url"):
        if record.get(key):
            _check(record[key], f"--{key.replace('_', '-')}")
    record["origins"] = [_origin(text) for text in record.get("origins") or []]
    server, redirect, found = _listen(record.get("redirect") or "http://127.0.0.1/callback")
    with server:
        verifier, found["state"] = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = {"response_type": "code", "client_id": record["client_id"], "redirect_uri": redirect, "state": found["state"],
                 "code_challenge": challenge, "code_challenge_method": "S256", **({"scope": record["scope"]} if record.get("scope") else {})}
        show(record["auth_url"] + ("&" if urlsplit(record["auth_url"]).query else "?") + urlencode(query))
        end = time.monotonic() + wait_s
        while "result" not in found:
            if (left := end - time.monotonic()) <= 0:
                raise OAuthError("no callback arrived in time")
            server.timeout = min(left, 1)
            server.handle_request()
    if found["result"] == "error":
        code = found["value"]
        raise OAuthError(f"the provider refused the login: {code if re.fullmatch(r'[\w.-]{1,60}', code, re.A) else 'no reason'}")
    record = _token(record, {"grant_type": "authorization_code", "code": found["value"], "redirect_uri": redirect, "code_verifier": verifier})
    _prepare()
    with locks.held(file.with_suffix(".lock")):
        _write(profile, record)
    return record


def revoke(profile: str) -> bool:
    """Delete the tokens of this computer. Return True if the provider also revoked them (RFC 7009)."""
    file = _file(profile)
    told = False
    if not file.exists():
        raise OAuthError(f"no OAuth profile {profile}")
    with locks.held(file.with_suffix(".lock")):
        try:
            record = json.loads(file.read_text(encoding="utf-8"))
            if record.get("revoke_url") and (token := record.get("refresh_token") or record.get("access_token")):
                told = post(record, record["revoke_url"], {"token": token}).effect == "applied"
        except (ValueError, LookupError):
            told = False  # the local copy goes away in each case
        finally:
            file.unlink(missing_ok=True)
    return told


def status() -> Sequence[str]:
    """One line for each profile. No token."""
    lines = []
    for profile in profiles():
        try:
            record = read(profile)
        except OAuthError as error:
            lines.append(f"{profile}  {error}")
            continue
        end = record.get("expires_at")
        life = "no end given" if end is None else f"valid until {time.strftime('%Y-%m-%d %H:%M', time.localtime(end))}" if end > time.time() else "expired"
        lines.append(f"{profile}  {life}  renewal: {'yes' if record.get('refresh_token') else 'no'}  "
                     f"scope: {record.get('granted_scope') or record.get('scope') or '-'}  origins: {', '.join(record.get('origins') or []) or 'as the policy permits'}")
    return lines
