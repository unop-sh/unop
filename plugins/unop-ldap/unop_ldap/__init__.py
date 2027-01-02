"""connection:ldap for OpenLDAP and Active Directory: SEARCH, ADD, MODIFY, DELETE, GROUP_ADD, and GROUP_REMOVE.

The target is ldaps://HOST/NAME with one way to write each name, thus the policy sees the real place in the directory.
"""

import asyncio
import base64
import contextlib
import ipaddress
import os
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.secrets import Redactor
from unop.policy import split

from . import wire
from .wire import escape, escape_dn

PORTS = {"ldaps": 636, "ldap": 389}
READ = ("cn", "sn", "givenName", "displayName", "name", "uid", "mail", "title", "department", "company", "manager", "telephoneNumber", "description", "ou", "o", "dc", "objectClass",
        "member", "uniqueMember", "memberUid", "memberOf", "sAMAccountName", "userPrincipalName", "userAccountControl", "employeeID", "employeeNumber", "whenCreated")
PASSWORDS = re.compile(r"userpassword|unicodepwd|dbcspwd|(?:lm|nt)pwdhistory|supplementalcredentials|sambantpassword|sambalmpassword|sambapasswordhistory|krb.*key.*|.*password|authpassword.*|"
                       r"ms-?mcs-?admpwd.*|mslaps-.*password.*|msds-managedpassword|pwdhistory|olcrootpw", re.I)
MEMBERS = {"member", "uniquemember", "memberuid"}
SCOPES = {"base": 0, "one": 1, "sub": 2}
MAX_ENTRIES, MAX_LIMIT, PAGE = 1000, 50000, 500
MAX_VALUE = 1024 * 1024
ARGS: dict[str, set[str]] = {"SEARCH": {"filter", "where", "scope", "attributes", "limit"}, "ADD": {"attributes"}, "MODIFY": {"replace", "add", "remove"}, "DELETE": set(),
                             "GROUP_ADD": {"member", "attribute"}, "GROUP_REMOVE": {"member", "attribute"}}
type Values = dict[str, list[Any]]


class LdapError(Exception):
    """The server refused, or the request cannot work. Nothing changed. The text has no secret."""


class Link:
    """One connection with a time limit for all its steps. It reads exactly one message at a time."""

    def __init__(self, host: str, port: int, until: float) -> None:
        self.host, self.until, self.last = host, until, 0
        self.sock = socket.create_connection((host, port), self.left())

    def left(self) -> float:
        if (left := self.until - time.monotonic()) <= 0:
            raise TimeoutError("the time is over")
        return left

    def secure(self, context: ssl.SSLContext) -> None:
        self.sock.settimeout(self.left())
        self.sock = context.wrap_socket(self.sock, server_hostname=self.host)

    def receive(self, size: int) -> bytes:
        parts = []
        while size:
            self.sock.settimeout(self.left())
            part = self.sock.recv(min(size, 65536))
            if not part:
                raise ConnectionError("the server closed the connection")
            parts.append(part)
            size -= len(part)
        return b"".join(parts)

    def send(self, body: bytes, controls: bytes = b"") -> None:
        self.last += 1
        self.sock.settimeout(self.left())
        self.sock.sendall(wire.tlv(wire.SEQUENCE, wire.number(self.last), body, controls))

    def answers(self) -> Iterator[tuple[int, bytes, bytes]]:
        while True:
            number, tag, body, controls = wire.message(self.receive)
            if number == 0:
                raise ConnectionError(f"the server ends the connection: {wire.result(body).text}")
            if number == self.last:
                yield tag, body, controls

    def ask(self, body: bytes) -> wire.Result:
        self.send(body)
        return wire.result(next(self.answers())[1])

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.sendall(wire.tlv(wire.SEQUENCE, wire.number(self.last + 1), wire.tlv(0x42)))  # unbind
        self.sock.close()


class Ldap:
    """The table [plugins.ldap]. read and write: the attributes that a workflow can read and change. No setting permits a password.

    starttls: for ldap://. false works only to this computer, or with allow_insecure_ldap of the operator.
    """

    idempotent = False
    operations = ("SEARCH", "ADD", "MODIFY", "DELETE", "GROUP_ADD", "GROUP_REMOVE")

    def __init__(self, *, read: Sequence[str] = READ, write: Sequence[str] = (), ca_file: str = "", starttls: bool = True, allow_insecure_ldap: bool = False) -> None:
        for name, value in (("read", read), ("write", write)):
            if isinstance(value, str) or not all(isinstance(item, str) and wire.ATTRIBUTE.fullmatch(item) for item in value):
                raise ValueError(f"{name} must be a list of attribute names")
            if bad := [item for item in value if PASSWORDS.fullmatch(item)]:
                raise ValueError(f"{name} cannot have {bad[0]}: the journal would keep the password")
        self._read, self._write = {item.lower(): item for item in read}, {item.lower() for item in write}
        self._ca, self._starttls, self._insecure = os.path.expanduser(ca_file), starttls, allow_insecure_ldap

    # What the policy sees

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict[str, Any](raw.args)
        if op not in self.operations:
            raise BlockedRequest(f"{where} the LDAP operations are {', '.join(self.operations)}")
        base, name = _base(raw.target)
        try:
            name = wire.canonical_dn(name)
            if unknown := sorted(args.keys() - ARGS[op]):
                raise ValueError(f"{op} does not take {unknown[0]}")
            args = {key: value for key, value in args.items() if value is not None}
            if op == "SEARCH":
                self._query(args)
                args["attributes"] = self._wanted(args)
            elif op in ("ADD", "MODIFY"):
                self._changes(op, args)
            elif op != "DELETE":
                if not isinstance(member := args.get("member"), str) or not member:
                    raise ValueError(f"{op} needs member")
                kind = args.setdefault("attribute", "member")
                if not isinstance(kind, str) or kind.lower() not in MEMBERS:
                    raise ValueError("attribute must be member, uniqueMember, or memberUid")
                if kind.lower() != "memberuid":
                    args["member"] = wire.canonical_dn(member)
        except ValueError as error:
            raise BlockedRequest(f"{where} {error}") from None
        return raw._replace(op=op, target=f"{base}/{name}", args=args)

    def classify(self, req: Request) -> Risk:
        return "read" if req.op.upper() == "SEARCH" else "mutate"

    def _readable(self, names: Sequence[str]) -> None:
        for name in names:
            if PASSWORDS.fullmatch(name):
                raise ValueError(f"unop never reads {name}")
            if name.lower() not in self._read:
                raise ValueError(f"the attribute {name} is not permitted. It must be in read of [plugins.ldap]")

    def _query(self, args: Mapping[str, Any]) -> wire.Filter:
        """The filter, too, can use only readable attributes: many questions with it would give the value of a hidden one."""
        given, where = args.get("filter"), args.get("where")
        if given is not None and where is not None:
            raise ValueError("give filter or where, not both")
        if where is not None:
            if not isinstance(where, dict) or not where or not all(isinstance(value, str) and value and wire.ATTRIBUTE.fullmatch(name) for name, value in where.items()):
                raise ValueError('where must be such as {"uid": "ann"}')
            query = wire.both([wire.equals(name, value) for name, value in where.items()])
        elif given is None or isinstance(given, str):
            query = wire.parse_filter(given or "(objectClass=*)")
        else:
            raise ValueError("filter must be a text")
        self._readable([name for name in sorted(query.attributes) if name.lower() != "objectclass"])
        if args.get("scope", "sub") not in SCOPES:
            raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
        if type(limit := args.get("limit", MAX_ENTRIES)) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        return query

    def _wanted(self, args: Mapping[str, Any]) -> list[str]:
        names = args.get("attributes", list(self._read.values()))
        if not isinstance(names, list) or not names or not all(isinstance(name, str) and wire.ATTRIBUTE.fullmatch(name) for name in names):
            raise ValueError("attributes must be a list of attribute names")
        self._readable(names)
        return names

    def _changes(self, op: str, args: Mapping[str, Any]) -> list[tuple[int, str, list[bytes]]]:
        """(operation, attribute, values) for each change."""
        tables = [(0, args.get("attributes"))] if op == "ADD" else [(number, args[key]) for number, key in enumerate(("add", "remove", "replace")) if key in args]
        found = []
        for number, table in tables:
            if not isinstance(table, dict) or not table:
                raise ValueError('write the attributes such as {"title": "Engineer"}')
            for name, value in table.items():
                if not wire.ATTRIBUTE.fullmatch(name):
                    raise ValueError(f"{name[:50]} is not an attribute name")
                if PASSWORDS.fullmatch(name):
                    raise ValueError(f"unop never changes {name}: the journal would keep the password")
                if name.lower() not in self._write:
                    raise ValueError(f"a change of {name} is not permitted. It must be in write of [plugins.ldap]")
                values = [_bytes(item) for item in (value if isinstance(value, list) else [value])]
                if not values and number != 2:
                    raise ValueError(f"{name} has no value")
                found.append((number, name, values))
        if not found:
            raise ValueError("MODIFY needs replace, add, or remove" if op == "MODIFY" else "ADD needs attributes")
        if len({name.lower() for _, name, _ in found}) < len(found):
            raise ValueError("an attribute is there two times. Use replace with all its values")
        return found

    # The server

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        return await asyncio.to_thread(self._send, req, secret, timeout_s)

    def _send(self, req: Request, secret: str | None, timeout_s: float) -> Response:
        user, _, password = (secret or "").partition(":")
        clean: Callable[[str], str] = Redactor([item for item in (secret, password) if item]).redact
        sent = [False]
        try:
            base, name = _base(req.target)
            with contextlib.closing(self._open(base, user, password, bool(secret), time.monotonic() + max(0.5, timeout_s - 1))) as link:
                return Response("", "applied", None, self._do(link, req, name, sent))
        except LdapError as error:
            return Response("", "none", None, clean(str(error)))
        except ssl.SSLCertVerificationError as error:
            return Response("", "none", None, f"the certificate of the server is not valid: {error.verify_message}. For a private CA, set ca_file in [plugins.ldap]")
        except (OSError, wire.WireError) as error:
            return Response("", "unknown" if sent[0] else "none", None, clean(f"{type(error).__name__}: {error}"))

    def _open(self, base: str, user: str, password: str, login: bool, until: float) -> Link:
        parts = urlsplit(base)
        host = parts.hostname or ""
        if login and not (user and password):  # RFC 4513, 5.1.2: many servers accept a name without a password, and then you are nobody
            raise LdapError("the secret for LDAP is USER:PASSWORD. USER is a name such as cn=unop,dc=example,dc=com, or unop@example.com for Active Directory")
        plain = parts.scheme == "ldap" and not self._starttls
        if plain and not self._insecure and not _loopback(host):
            raise LdapError("LDAP without TLS sends the password and all data as plain text. Use ldaps://, or starttls. For your own network, the operator can set allow_insecure_ldap = true"
                            " in [plugins.ldap] of policy.toml")
        try:
            context = None if plain else ssl.create_default_context(cafile=self._ca or None)
        except OSError as error:
            raise LdapError(f"ca_file {self._ca} is not a readable PEM certificate: {error.strerror or error}") from None
        link = Link(host, parts.port or PORTS[parts.scheme], until)
        try:
            if context and parts.scheme == "ldap":
                _good(link.ask(wire.tlv(wire.EXTENDED, wire.tlv(0x80, wire.STARTTLS))), "STARTTLS")
            if context:
                link.secure(context)
            if login:
                _good(link.ask(wire.tlv(wire.BIND, wire.number(3), wire.text(user), wire.text(password, 0x80))), "the login")
        except BaseException:
            link.close()
            raise
        return link

    def _do(self, link: Link, req: Request, name: str, sent: list[bool]) -> dict[str, Any]:
        args: Any = req.args
        if req.op == "SEARCH":
            return self._search(link, name, self._query(args).raw, SCOPES[args.get("scope", "sub")], self._wanted(args), args.get("limit", MAX_ENTRIES))
        if req.op in ("GROUP_ADD", "GROUP_REMOVE"):
            adds = req.op == "GROUP_ADD"
            sent[0] = True
            reply = link.ask(_modify(name, [(0 if adds else 1, args["attribute"], [args["member"].encode()])]))
            already = reply.code in ((20, 68) if adds else (16,))  # 68: Active Directory
            if not adds and reply.code == 53:  # Active Directory says only that it does not want to. Look at the group
                group = self._entry(link, name, [args["attribute"]])
                already = args["member"].lower() not in {str(value).lower() for value in group.get(args["attribute"], [])}
            return {"dn": name, "member": args["member"], "changed": False} if already else {"dn": _good(reply, name), "member": args["member"], "changed": True}
        if req.op == "ADD":
            rows = [_attribute(key, values) for _, key, values in self._changes("ADD", args)]
            sent[0] = True
            _good(link.ask(wire.tlv(wire.ADD, wire.text(name), wire.tlv(wire.SEQUENCE, *rows))), name)
            return {"dn": name}
        if req.op == "DELETE":
            before = self._entry(link, name, sorted({*self._read, *self._write}))
            sent[0] = True
            _good(link.ask(wire.text(name, wire.DELETE)), name)
            return {"dn": name, "before": before}
        changes = self._changes("MODIFY", args)
        old = {key.lower(): values for key, values in self._entry(link, name, [key for _, key, _ in changes]).items()}
        sent[0] = True
        _good(link.ask(_modify(name, changes)), name)
        return {"dn": name, "before": {key: old.get(key.lower(), []) for _, key, _ in changes}}

    def _entry(self, link: Link, name: str, attributes: Sequence[str]) -> Values:
        found: Any = self._search(link, name, wire.parse_filter("(objectClass=*)").raw, 0, attributes, 1)["entries"]
        if not found:
            raise LdapError(f"{name}: noSuchObject")
        return found[0]["attributes"]  # type: ignore[no-any-return]

    def _search(self, link: Link, name: str, query: bytes, scope: int, attributes: Sequence[str], limit: int) -> dict[str, Any]:
        """Page by page, because Active Directory gives 1000 entries at most in one answer. unop does not follow a reference to a different server."""
        entries: list[dict[str, Any]] = []
        elsewhere: list[str] = []
        permitted, cookie = {item.lower() for item in attributes}, b""
        while True:
            link.send(wire.tlv(wire.SEARCH, wire.text(name), wire.number(scope, wire.ENUM), wire.number(0, wire.ENUM), wire.number(0), wire.number(0), wire.tlv(0x01, b"\0"), query,
                               wire.tlv(wire.SEQUENCE, *map(wire.text, attributes))), wire.page_control(min(PAGE, limit + 1), cookie))
            for tag, body, controls in link.answers():
                if tag == wire.ENTRY:
                    cursor = wire.Cursor(body)
                    dn, values = cursor.take(wire.OCTETS).decode(errors="replace"), {}
                    for row in wire.Cursor(cursor.take(wire.SEQUENCE)).all(wire.SEQUENCE):
                        inner = wire.Cursor(row)
                        key = inner.take(wire.OCTETS).decode(errors="replace")
                        if key.partition(";")[0].lower() in permitted:
                            values[key] = [_shown(value) for value in wire.Cursor(inner.take(wire.SET)).all(wire.OCTETS)]
                    entries.append({"dn": dn, "attributes": values})
                elif tag == wire.REFERENCE:
                    elsewhere += [url.decode(errors="replace") for url in wire.Cursor(body).all(wire.OCTETS)]
                elif tag == wire.DONE:
                    reply, cookie = wire.result(body), wire.page_cookie(controls)
                    break
            full = len(entries) > limit or reply.code == 4 and bool(entries)
            if not full:
                _good(reply, name)
            if full or not cookie:
                return {"entries": entries[:limit], "complete": not full, **({"elsewhere": elsewhere} if elsewhere else {})}


def _modify(name: str, changes: Sequence[tuple[int, str, list[bytes]]]) -> bytes:
    return wire.tlv(wire.MODIFY, wire.text(name), wire.tlv(wire.SEQUENCE, *(wire.tlv(wire.SEQUENCE, wire.number(kind, wire.ENUM), _attribute(key, values)) for kind, key, values in changes)))


def _attribute(name: str, values: Sequence[bytes]) -> bytes:
    return wire.tlv(wire.SEQUENCE, wire.text(name), wire.tlv(wire.SET, *(wire.tlv(wire.OCTETS, value) for value in values)))


def _good(reply: wire.Result, what: str) -> str:
    if reply.code:
        raise LdapError(f"{what}: {reply.name}" + (f": {reply.text[:500]}" if reply.text else ""))
    return what


def _bytes(value: Any) -> bytes:
    """A text, or {"base64": "..."} for a value that is not a text, as SEARCH gives it."""
    if isinstance(value, dict) and value.keys() == {"base64"} and isinstance(value["base64"], str):
        raw = base64.b64decode(value["base64"], validate=True)
    elif isinstance(value, str):
        raw = value.encode()
    else:
        raise ValueError("a value must be a text, a list of texts, or {\"base64\": \"...\"}")
    if not raw or len(raw) > MAX_VALUE:
        raise ValueError("a value is empty. To remove an attribute, replace it with []" if not raw else "a value is too long")
    return raw


def _shown(raw: bytes) -> Json:
    try:
        found = raw.decode()
        if all(character.isprintable() or character in "\r\n\t" for character in found):
            return found
    except UnicodeDecodeError:
        pass
    return {"base64": base64.b64encode(raw).decode()}


def _base(url: str) -> tuple[str, str]:
    try:
        base, name = split(url)
    except ValueError as error:
        raise BlockedRequest(str(error)) from None
    if urlsplit(base).scheme not in PORTS or "@" in base:
        raise BlockedRequest("base_url must be ldaps://HOST or ldap://HOST. The user is in the secret")
    return base, name


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


__all__ = ["Ldap", "LdapError", "escape", "escape_dn"]
