"""Names, filters, and a small directory on a real socket with TLS. test_live.py has the same with OpenLDAP and Samba."""

import asyncio
import re
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop.policy import accepted_layer, plugin_table
from unop_ldap import Ldap, escape, escape_dn, wire

BASE = "dc=example,dc=com"
PEOPLE, VPN = f"ou=people,{BASE}", f"cn=vpn,ou=groups,{BASE}"
ANN = f"uid=ann,{PEOPLE}"
PASSWORD = "p4ss:w0rd-of-unop"
LOGIN = f"cn=unop,{BASE}:{PASSWORD}"


@pytest.fixture(scope="session")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("pki")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                    "-keyout", str(folder / "key"), "-out", str(folder / "cert")], check=True, capture_output=True)
    return folder


class Directory:
    """It knows bind, StartTLS, search with pages, and all changes. It keeps the first bytes that came without TLS."""

    def __init__(self, pki: Path, tls: str) -> None:
        self.entries: dict[str, dict[str, list[bytes]]] = {
            PEOPLE: {"ou": [b"people"]}, VPN: {"cn": [b"vpn"], "member": [b"uid=bob," + PEOPLE.encode()]},
            **{f"uid=u{n},{PEOPLE}": {"uid": [f"u{n}".encode()], "cn": [b"User"]} for n in range(1200)},
            ANN: {"uid": [b"ann"], "cn": [b"Ann"], "title": [b"Clerk"], "jpegPhoto": [b"\xff\xd8"], "userPassword": [b"{SSHA}hash"]}}
        self.plain, self.binds, self.script = b"", 0, ""
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(pki / "cert", pki / "key")
        self.tls = tls
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"{'ldaps' if tls == 'ldaps' else 'ldap'}://127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            try:
                sock, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.guarded, args=(sock,), daemon=True).start()

    def guarded(self, sock: socket.socket) -> None:
        try:
            self.serve(self.context.wrap_socket(sock, server_side=True) if self.tls == "ldaps" else sock)
        except (OSError, EOFError):
            pass
        finally:
            sock.close()

    def serve(self, sock: socket.socket) -> None:
        def receive(size: int) -> bytes:
            data = b""
            while len(data) < size:
                part = sock.recv(size - len(data))
                if not part:
                    raise EOFError
                data += part
            if not isinstance(sock, ssl.SSLSocket):
                self.plain += data
            return data

        def reply(tag: int, code: int = 0, text: str = "", controls: bytes = b"") -> None:
            sock.sendall(wire.tlv(wire.SEQUENCE, wire.number(number), wire.tlv(tag, wire.number(code, wire.ENUM), wire.text(""), wire.text(text)), controls))

        while True:
            number, tag, body, controls = wire.message(receive)
            cursor = wire.Cursor(body)
            if self.script == "close" and tag not in (wire.BIND, wire.SEARCH):
                raise EOFError
            if tag == wire.EXTENDED:
                if self.tls == "none":
                    reply(0x78, 2, "no TLS here")
                    continue
                reply(0x78)
                sock = self.context.wrap_socket(sock, server_side=True)
            elif tag == wire.BIND:
                cursor.take(wire.INTEGER)
                user, password = cursor.take(wire.OCTETS).decode(), cursor.take(0x80).decode()
                self.binds += 1
                reply(0x61, 0 if f"{user}:{password}" == LOGIN else 49, f"no, {password} is wrong")
            elif tag == wire.SEARCH:
                self.search(sock, number, cursor, controls, reply)
            elif tag == wire.DELETE:
                reply(0x6B, 0 if self.entries.pop(body.decode(), None) else 32)
            elif tag == wire.ADD:
                name = cursor.take(wire.OCTETS).decode()
                rows = [wire.Cursor(row) for row in wire.Cursor(cursor.take(wire.SEQUENCE)).all(wire.SEQUENCE)]
                if name in self.entries:
                    reply(0x69, 68)
                    continue
                self.entries[name] = {row.take(wire.OCTETS).decode(): list(wire.Cursor(row.take(wire.SET)).all(wire.OCTETS)) for row in rows}
                reply(0x69)
            elif tag == wire.MODIFY:
                reply(0x67, self.modify(cursor))
            else:
                return

    def modify(self, cursor: wire.Cursor) -> int:
        entry = self.entries[cursor.take(wire.OCTETS).decode()]
        for change in wire.Cursor(cursor.take(wire.SEQUENCE)).all(wire.SEQUENCE):
            inner = wire.Cursor(change)
            kind, row = inner.take(wire.ENUM)[0], wire.Cursor(inner.take(wire.SEQUENCE))
            name, values = row.take(wire.OCTETS).decode(), list(wire.Cursor(row.take(wire.SET)).all(wire.OCTETS))
            old = entry.setdefault(name, [])
            if kind == 0 and set(values) & set(old):
                return 20
            if kind == 1 and not set(values) <= set(old):
                return 16
            entry[name] = values if kind == 2 else old + values if kind == 0 else [value for value in old if value not in values]
            if not entry[name]:
                del entry[name]
        return 0

    def search(self, sock: socket.socket, number: int, cursor: wire.Cursor, controls: bytes, reply: Any) -> None:
        name, scope = cursor.take(wire.OCTETS).decode(), cursor.take(wire.ENUM)[0]
        for tag in (wire.ENUM, wire.INTEGER, wire.INTEGER, 0x01):
            cursor.take(tag)
        kind, query = cursor.next()
        wanted = [item.decode().lower() for item in wire.Cursor(cursor.take(wire.SEQUENCE)).all(wire.OCTETS)]
        if name not in self.entries and name != BASE:
            reply(wire.DONE, 32)
            return
        found = [(dn, entry) for dn, entry in self.entries.items() if dn == name or scope and dn.endswith("," + name)]
        if kind == 0xA3:
            inner = wire.Cursor(query)
            key, value = inner.take(wire.OCTETS).decode(), inner.take(wire.OCTETS)
            found = [(dn, entry) for dn, entry in found if value in entry.get(key, [])]
        control = wire.Cursor(next(iter(wire.Cursor(controls).all(wire.SEQUENCE))))
        control.next()
        control.next()
        page = wire.Cursor(wire.Cursor(control.take(wire.OCTETS)).take(wire.SEQUENCE))
        size, start = int.from_bytes(page.take(wire.INTEGER)), int(page.take(wire.OCTETS) or b"0")
        for dn, entry in found[start:start + size]:
            extra = {"userPassword": entry["userPassword"]} if "userPassword" in entry else {}  # a server that gives too much
            rows = [wire.tlv(wire.SEQUENCE, wire.text(key), wire.tlv(wire.SET, *(wire.tlv(wire.OCTETS, value) for value in values)))
                    for key, values in (entry | extra).items() if key.lower() in wanted or key in extra]
            sock.sendall(wire.tlv(wire.SEQUENCE, wire.number(number), wire.tlv(wire.ENTRY, wire.text(dn), wire.tlv(wire.SEQUENCE, *rows))))
        after = str(start + size).encode() if start + size < len(found) else b""
        reply(wire.DONE, 0, "", wire.tlv(0xA0, wire.tlv(wire.SEQUENCE, wire.tlv(wire.OCTETS, wire.PAGES), wire.tlv(wire.OCTETS, wire.tlv(wire.SEQUENCE, wire.number(0), wire.tlv(wire.OCTETS, after))))))


@pytest.fixture(params=["ldaps", "starttls"])
def directory(request: pytest.FixtureRequest, pki: Path) -> Iterator[Directory]:
    server = Directory(pki, request.param)
    yield server
    server.server.close()


def ask(server: Directory, pki: Path, op: str, name: str, secret: str | None = LOGIN, table: dict[str, Any] | None = None, **args: Any) -> Response:
    settings: dict[str, Any] = {"write": ["title", "cn", "uid", "objectClass", "jpegPhoto"], "ca_file": str(pki / "cert")} | (table or {})
    driver = Ldap(**settings)
    request = driver.canonicalize(Request("d", op, f"{server.url}/{name}", args))
    return asyncio.run(driver.send(request, secret, "k", 8))


# Names and filters

@pytest.mark.parametrize("raw, name", [
    ("UID=ann, OU=People ,dc=x", "uid=ann,ou=People,dc=x"), ("cn=a\\, b,dc=x", "cn=a\\2c b,dc=x"), ("cn=a\\2C\\ b,dc=x", "cn=a\\2c b,dc=x"), ("cn=\\ a\\ ,dc=x", "cn=\\20a\\20,dc=x"),
    ("cn=M\\C3\\BCller,dc=x", "cn=Müller,dc=x"), ("cn=a=b,dc=x", "cn=a\\3db,dc=x"), ("cn=a\\\\,dc=x", "cn=a\\5c,dc=x"), ("cn=\\#1,dc=x", "cn=\\231,dc=x")])
def test_a_name_has_one_form(raw: str, name: str) -> None:
    assert wire.canonical_dn(raw) == name == wire.canonical_dn(name)


@pytest.mark.parametrize("raw", ["", "ann", "uid=ann,", ",uid=ann", "uid=ann,,dc=x", "uid=,dc=x", "uid=ann\\", "2.5.4.3=ann,dc=x", "cn=a+uid=b,dc=x", 'cn="a,b",dc=x', "cn=a;dc=x", "cn=#0401,dc=x", "cn=\\zz,dc=x", "cn=\\ff,dc=x"])
def test_a_wrong_name_is_refused(raw: str) -> None:
    with pytest.raises(ValueError):
        wire.canonical_dn(raw)


def test_a_value_cannot_look_like_a_different_place() -> None:
    evil = f"cn=x\\,{PEOPLE}"  # one part with the value "x,ou=people", directly below example.com
    assert re.fullmatch(r".*," + re.escape(PEOPLE), evil) and not re.fullmatch(r".*," + re.escape(PEOPLE), wire.canonical_dn(evil))
    assert wire.canonical_dn(f"uid={escape_dn('x,ou=admins')},{PEOPLE}") == f"uid=x\\2cou\\3dadmins,{PEOPLE}"
    for value in (" a ", "#a", 'q"+;<>=\\', "a\nb", "ü"):
        assert wire._plain(escape_dn(value)) == value


def test_filters_of_the_rfc() -> None:
    query = wire.parse_filter(r"(&(objectClass=person)(|(cn=Bab*J*n)(sn>=a\2a)(!(mail=*)))(memberOf:1.2.840.113556.1.4.1941:=cn=g,dc=x)(uid~=b))")
    assert query.attributes == {"objectClass", "cn", "sn", "mail", "memberOf", "uid"}
    assert wire.parse_filter("(cn=Bab*J*n)").raw == wire.tlv(0xA4, wire.text("cn"), wire.tlv(wire.SEQUENCE, wire.text("Bab", 0x80), wire.text("J", 0x81), wire.text("n", 0x82)))
    assert wire.parse_filter(f"(uid={escape('*)(uid=*')})").raw == wire.equals("uid", "*)(uid=*").raw
    for wrong in ("", "uid=ann", "(uid=ann", "(uid=ann))", "(uid=ann)(a=b)", "(&)", "(!(a=b)(c=d))", "(=x)", r"(uid=\zz)", "(uid=a(b)", "(2.5.4.35=x)", "(uid=**)", "(" * 5000):
        with pytest.raises(ValueError):
            wire.parse_filter(wrong)


def test_a_wrong_answer_gives_only_one_kind_of_error() -> None:
    raw = wire.tlv(wire.SEQUENCE, wire.number(1), wire.tlv(wire.DONE, wire.number(0, wire.ENUM), wire.text(""), wire.text("")), wire.page_control(5, b"x"))
    for at in range(len(raw)):
        for changed in (raw[:at], raw[:at] + bytes([raw[at] ^ 0xFF]) + raw[at + 1:]):
            data = bytearray(changed)

            def receive(size: int) -> bytes:
                part = bytes(data[:size])
                del data[:size]
                if len(part) < size:
                    raise ConnectionError
                return part

            try:
                _, _, body, controls = wire.message(receive)
                wire.result(body)
                wire.page_cookie(controls)
            except (wire.WireError, ConnectionError):
                pass


# With a directory

def test_search_with_pages(directory: Directory, pki: Path) -> None:
    all_: Any = ask(directory, pki, "SEARCH", PEOPLE, limit=5000).body
    assert len(all_["entries"]) == 1202 and all_["complete"]
    some: Any = ask(directory, pki, "SEARCH", PEOPLE, limit=700).body
    assert len(some["entries"]) == 700 and not some["complete"]
    ann: Any = ask(directory, pki, "SEARCH", PEOPLE, where={"uid": "ann"}).body
    assert ann["entries"] == [{"dn": ANN, "attributes": {"uid": ["ann"], "cn": ["Ann"], "title": ["Clerk"]}}]  # no hash of the password
    photo: Any = ask(directory, pki, "SEARCH", ANN, table={"read": ["jpegPhoto"]}, scope="base").body
    assert photo["entries"][0]["attributes"] == {"jpegPhoto": [{"base64": "/9g="}]}
    assert ask(directory, pki, "SEARCH", f"ou=none,{BASE}").body == f"ou=none,{BASE}: noSuchObject"


def test_changes_and_what_was_before(directory: Directory, pki: Path) -> None:
    changed: Any = ask(directory, pki, "MODIFY", ANN, replace={"title": "Engineer", "jpegPhoto": []}).body
    assert changed == {"dn": ANN, "before": {"title": ["Clerk"], "jpegPhoto": [{"base64": "/9g="}]}} and "jpegPhoto" not in directory.entries[ANN]
    ask(directory, pki, "MODIFY", ANN, replace=changed["before"])
    assert directory.entries[ANN]["title"] == [b"Clerk"] and directory.entries[ANN]["jpegPhoto"] == [b"\xff\xd8"]
    eve = f"uid=eve,{PEOPLE}"
    assert ask(directory, pki, "ADD", eve, attributes={"objectClass": ["person"], "uid": "eve", "cn": "Eve"}).effect == "applied"
    again = ask(directory, pki, "ADD", eve, attributes={"objectClass": ["person"], "cn": "Eve"})
    assert (again.effect, again.body) == ("none", f"{eve}: entryAlreadyExists")
    gone: Any = ask(directory, pki, "DELETE", eve).body
    assert gone["before"] == {"objectClass": ["person"], "uid": ["eve"], "cn": ["Eve"]} and eve not in directory.entries
    assert ask(directory, pki, "DELETE", eve).effect == "none"


def test_groups_know_if_something_changed(directory: Directory, pki: Path) -> None:
    results = [ask(directory, pki, op, VPN, member=ANN.replace(",", ", ")).body["changed"] for op in ("GROUP_ADD", "GROUP_ADD", "GROUP_REMOVE", "GROUP_REMOVE")]  # type: ignore[index, call-overload]
    assert results == [True, False, True, False] and directory.entries[VPN]["member"] == [f"uid=bob,{PEOPLE}".encode()]


def test_the_password_only_goes_over_tls(directory: Directory, pki: Path) -> None:
    ask(directory, pki, "SEARCH", ANN)
    assert directory.binds == 1 and PASSWORD.encode() not in directory.plain and ANN.encode() not in directory.plain
    wrong = ask(directory, pki, "SEARCH", ANN, secret=f"cn=unop,{BASE}:very-wrong-1")
    assert wrong.effect == "none" and "the login: invalidCredentials" in str(wrong.body) and "very-wrong-1" not in str(wrong.body)
    driver = Ldap()  # it does not know the CA
    reply = asyncio.run(driver.send(driver.canonicalize(Request("d", "SEARCH", f"{directory.url}/{ANN}", {})), LOGIN, "k", 8))
    assert reply.effect == "none" and "set ca_file" in str(reply.body) and directory.binds == 2


def test_a_server_without_tls_gets_no_password(pki: Path) -> None:
    server = Directory(pki, "none")
    refused = ask(server, pki, "SEARCH", ANN)
    assert refused.effect == "none" and "STARTTLS: protocolError" in str(refused.body) and server.binds == 0 and PASSWORD.encode() not in server.plain
    assert ask(server, pki, "SEARCH", ANN, table={"starttls": False}).effect == "applied"  # this computer
    far = asyncio.run(Ldap(starttls=False).send(Request("d", "SEARCH", f"ldap://192.0.2.1/{ANN}", {}), LOGIN, "k", 1))
    assert far.effect == "none" and "allow_insecure_ldap" in str(far.body)
    assert plugin_table([accepted_layer([], {"plugins": {"ldap": {"starttls": False, "allow_insecure_ldap": True}}})], "ldap") == {"starttls": False}
    server.server.close()


def test_a_broken_connection_during_a_change_is_unknown(directory: Directory, pki: Path) -> None:
    directory.script = "close"
    if directory.tls == "ldaps":
        assert ask(directory, pki, "MODIFY", ANN, replace={"title": "x"}).effect == "unknown"
        assert ask(directory, pki, "GROUP_ADD", VPN, member=ANN).effect == "unknown"
    with socket.create_server(("127.0.0.1", 0)) as closed:
        directory.url = f"ldaps://127.0.0.1:{closed.getsockname()[1]}"
    assert ask(directory, pki, "MODIFY", ANN, replace={"title": "x"}).effect == "none"  # nobody is there


@pytest.mark.parametrize("secret", ["cn=unop", "cn=unop:", ":password"])
def test_a_login_without_a_password_is_refused(directory: Directory, pki: Path, secret: str) -> None:
    reply = ask(directory, pki, "SEARCH", ANN, secret=secret)
    assert reply.effect == "none" and "USER:PASSWORD" in str(reply.body) and directory.binds == 0


# The rules

@pytest.mark.parametrize("op, name, args, text", [
    ("SEARCH", ANN, {"filter": "(userPassword=a*)"}, "never reads userPassword"), ("SEARCH", ANN, {"filter": "(|(uid=a)(homePhone=1*))"}, "homePhone is not permitted"),
    ("SEARCH", ANN, {"where": {"unicodePwd": "x"}}, "never reads"), ("SEARCH", ANN, {"attributes": ["ms-Mcs-AdmPwd"]}, "never reads"), ("SEARCH", ANN, {"attributes": ["homePhone"]}, "read of [plugins.ldap]"),
    ("SEARCH", ANN, {"attributes": ["*"]}, "list of attribute names"), ("SEARCH", ANN, {"where": {"uid": "a"}, "filter": "(uid=a)"}, "not both"), ("SEARCH", ANN, {"where": {}}, "where must"),
    ("SEARCH", ANN, {"scope": "all"}, "scope"), ("SEARCH", ANN, {"limit": 0}, "limit"), ("SEARCH", "ann", {}, "write a name"), ("RENAME", ANN, {}, "operations are"),
    ("MODIFY", ANN, {"replace": {"userPassword": "x"}}, "never changes"), ("MODIFY", ANN, {"replace": {"memberOf": "x"}}, "write of [plugins.ldap]"), ("MODIFY", ANN, {}, "needs replace"),
    ("MODIFY", ANN, {"replace": {"title": "a"}, "add": {"Title": "b"}}, "two times"), ("MODIFY", ANN, {"add": {"title": []}}, "no value"), ("MODIFY", ANN, {"replace": {"title": 5}}, "must be a text"),
    ("MODIFY", ANN, {"replace": {"title;binary": "x"}}, "not an attribute name"), ("ADD", ANN, {"attributes": {}}, "write the attributes"), ("DELETE", ANN, {"x": 1}, "does not take x"),
    ("GROUP_ADD", VPN, {}, "needs member"), ("GROUP_ADD", VPN, {"member": "ann"}, "write a name"), ("GROUP_ADD", VPN, {"member": ANN, "attribute": "title"}, "attribute must be")])
def test_a_wrong_request_is_refused_before_it_is_sent(op: str, name: str, args: dict[str, Any], text: str) -> None:
    with pytest.raises(BlockedRequest, match=re.escape(text)):
        Ldap(write=["title"]).canonicalize(Request("d", op, f"ldaps://h/{name}", args))


def test_settings_and_risk() -> None:
    tables: list[tuple[dict[str, Any], str]] = [({"read": ["cn", "userPassword"]}, "the journal would keep"), ({"write": "title"}, "must be a list"), ({"write": ["2.5.4.35"]}, "must be a list")]
    for table, text in tables:
        with pytest.raises(ValueError, match=text):
            Ldap(**table)
    assert [Ldap().classify(Request("d", op, "", {})) for op in Ldap.operations] == ["read"] + ["mutate"] * 5
    with pytest.raises(BlockedRequest, match="ldaps://"):
        Ldap().canonicalize(Request("d", "SEARCH", f"https://h/{ANN}", {}))
