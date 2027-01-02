"""The messages of LDAP version 3 (RFC 4511): the BER that they use, names (RFC 4514), and filters (RFC 4515)."""

import re
from collections.abc import Callable, Iterable, Sequence
from typing import NamedTuple

INTEGER, OCTETS, ENUM, SEQUENCE, SET = 0x02, 0x04, 0x0A, 0x30, 0x31
BIND, SEARCH, MODIFY, ADD, DELETE, EXTENDED = 0x60, 0x63, 0x66, 0x68, 0x4A, 0x77
ENTRY, DONE, REFERENCE = 0x64, 0x65, 0x73
STARTTLS, PAGES = b"1.3.6.1.4.1.1466.20037", b"1.2.840.113556.1.4.319"
MAX_MESSAGE = 32 * 1024 * 1024
ATTRIBUTE = re.compile(r"[A-Za-z][A-Za-z0-9-]*", re.A)
SPECIAL = re.compile(r'[\x00-\x1f\x7f"+,;<=>\\]')  # in a name, written as \xx
RESULTS = {1: "operationsError", 2: "protocolError", 3: "timeLimitExceeded", 4: "sizeLimitExceeded", 7: "authMethodNotSupported", 8: "strongerAuthRequired", 10: "referral",
           11: "adminLimitExceeded", 13: "confidentialityRequired", 16: "noSuchAttribute", 17: "undefinedAttributeType", 18: "inappropriateMatching", 19: "constraintViolation",
           20: "attributeOrValueExists", 21: "invalidAttributeSyntax", 32: "noSuchObject", 34: "invalidDNSyntax", 48: "inappropriateAuthentication", 49: "invalidCredentials",
           50: "insufficientAccessRights", 51: "busy", 52: "unavailable", 53: "unwillingToPerform", 64: "namingViolation", 65: "objectClassViolation", 66: "notAllowedOnNonLeaf",
           67: "notAllowedOnRDN", 68: "entryAlreadyExists", 80: "other"}


class WireError(Exception):
    """The server sent something that is not LDAP."""


class Result(NamedTuple):
    code: int
    text: str

    @property
    def name(self) -> str:
        return RESULTS.get(self.code, f"result {self.code}")


def tlv(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = len(body)
    if size < 128:
        return bytes([tag, size]) + body
    length = size.to_bytes((size.bit_length() + 7) // 8)
    return bytes([tag, 128 | len(length)]) + length + body


def number(value: int, tag: int = INTEGER) -> bytes:
    return tlv(tag, value.to_bytes(value.bit_length() // 8 + 1))


def text(value: str, tag: int = OCTETS) -> bytes:
    return tlv(tag, value.encode())


class Cursor:
    """Read one element after the other. Each length is checked."""

    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def next(self) -> tuple[int, bytes]:
        head = self.data[self.at:self.at + 6]
        if len(head) < 2:
            raise WireError("an answer of the server is too short")
        size, start = head[1], self.at + 2
        if size > 127:
            count = size & 127
            if not 1 <= count <= 4 or len(head) < 2 + count:
                raise WireError("an answer of the server has a wrong length")
            size, start = int.from_bytes(head[2:2 + count]), start + count
        if start + size > len(self.data):
            raise WireError("an answer of the server is too short")
        self.at = start + size
        return head[0], self.data[start:self.at]

    def take(self, wanted: int) -> bytes:
        tag, body = self.next()
        if tag != wanted:
            raise WireError("an answer of the server is not valid")
        return body

    def all(self, wanted: int) -> Iterable[bytes]:
        while self.at < len(self.data):
            yield self.take(wanted)


def message(receive: Callable[[int], bytes]) -> tuple[int, int, bytes, bytes]:
    """Read exactly one message. Return its ID, the type, the content, and the controls."""
    head = receive(2)
    size = head[1]
    if size > 127:
        if not 1 <= size & 127 <= 4:
            raise WireError("the server does not speak LDAP")
        size = int.from_bytes(receive(size & 127))
    if head[0] != SEQUENCE or size > MAX_MESSAGE:
        raise WireError("the server does not speak LDAP" if head[0] != SEQUENCE else "an answer of the server is too long")
    cursor = Cursor(receive(size))
    raw = cursor.take(INTEGER)
    tag, body = cursor.next()
    return int.from_bytes(raw), tag, body, cursor.next()[1] if cursor.at < len(cursor.data) else b""


def result(body: bytes) -> Result:
    cursor = Cursor(body)
    code = int.from_bytes(cursor.take(ENUM))
    cursor.take(OCTETS)
    said = cursor.take(OCTETS).decode(errors="replace").strip("\x00 \r\n")
    if code == 10 and cursor.at < len(body) and (row := cursor.next())[0] == 0xA3:
        said = "ask " + ", ".join(url.decode(errors="replace") for url in Cursor(row[1]).all(OCTETS))
    return Result(code, said)


def page_cookie(controls: bytes) -> bytes:
    for control in Cursor(controls).all(SEQUENCE):
        cursor = Cursor(control)
        if cursor.take(OCTETS) == PAGES:
            tag, value = cursor.next()
            if tag != OCTETS:
                value = cursor.take(OCTETS)
            inner = Cursor(Cursor(value).take(SEQUENCE))
            inner.take(INTEGER)
            return inner.take(OCTETS)
    return b""


def page_control(size: int, cookie: bytes) -> bytes:
    return tlv(0xA0, tlv(SEQUENCE, tlv(OCTETS, PAGES), tlv(0x01, b"\xff"), tlv(OCTETS, tlv(SEQUENCE, number(size), tlv(OCTETS, cookie)))))


# Names

def escape_dn(value: str) -> str:
    """One value for a name, such as f"uid={escape_dn(user)},ou=people,dc=example,dc=com". A comma in it cannot start a new part."""
    out = SPECIAL.sub(lambda match: f"\\{ord(match[0]):02x}", value)
    out = re.sub(r"^[ #]", lambda match: f"\\{ord(match[0]):02x}", out)
    return re.sub(r" $", r"\\20", out)


def _plain(value: str) -> str:
    """Remove the escapes of one value. Raise ValueError if a special character has none."""
    raw, at = b"", 0
    value = value.lstrip(" ")
    while value.endswith(" ") and not re.search(r"(?<!\\)(?:\\\\)*\\ $", value):
        value = value[:-1]
    while at < len(value):
        character = value[at]
        if character == "\\":
            if match := re.compile(r"[0-9A-Fa-f]{2}", re.A).match(value, at + 1):
                raw, at = raw + bytes.fromhex(match[0]), at + 3
                continue
            if value[at + 1:at + 2] not in tuple(' "#+,;<=>\\'):
                raise ValueError("a name has a wrong escape")
            raw, at = raw + value[at + 1].encode(), at + 2
            continue
        if character in '"+;<>':
            raise ValueError(f"write {character} in a value of a name as \\{ord(character):02x}")
        raw, at = raw + character.encode(), at + 1
    try:
        found = raw.decode()
    except UnicodeDecodeError:
        raise ValueError("a name is not UTF-8") from None
    if not found or value.startswith("#"):
        raise ValueError("a name has a part without a value" if not found else "write # at the start of a value as \\23")
    return found


def canonical_dn(name: str) -> str:
    """One way to write each name: attributes in small letters, no space around a comma, and each special character as \\xx. Thus no name can look like a name in a different place."""
    pieces, at = [""], 0
    while at < len(name):
        size = 2 if name[at] == "\\" else 1
        if name[at] == ",":
            pieces.append("")
        else:
            pieces[-1] += name[at:at + size]
        at += size
    parts = []
    for part in pieces:
        attribute, equals, value = part.partition("=")
        attribute = attribute.strip(" ")
        if not equals or not ATTRIBUTE.fullmatch(attribute):
            raise ValueError("write a name such as uid=ann,ou=people,dc=example,dc=com")
        parts.append(f"{attribute.lower()}={escape_dn(_plain(value))}")
    return ",".join(parts)


# Filters

def escape(value: str) -> str:
    """One value for a filter. With it, a * or a bracket in the value is only a character."""
    return re.sub(r"[\x00()*\\]", lambda match: f"\\{ord(match[0]):02x}", value)


class Filter(NamedTuple):
    raw: bytes
    attributes: frozenset[str]


def equals(attribute: str, value: str) -> Filter:
    return Filter(tlv(0xA3, text(attribute), text(value)), frozenset([attribute]))


def both(parts: Sequence[Filter]) -> Filter:
    return parts[0] if len(parts) == 1 else Filter(tlv(0xA0, *(part.raw for part in parts)), frozenset().union(*(part.attributes for part in parts)))


def _value(raw: str) -> bytes:
    if re.search(r"[()*\x00]|\\(?![0-9A-Fa-f]{2})", raw):
        raise ValueError(r"in a filter, write ( ) * and \ in a value as \28 \29 \2a and \5c")
    return b"".join(bytes.fromhex(part[1:]) if part.startswith("\\") else part.encode() for part in re.findall(r"\\[0-9A-Fa-f]{2}|[^\\]+", raw))


def parse_filter(source: str) -> Filter:
    found, at = _filter(source, 0, 0)
    if at != len(source):
        raise ValueError("the filter has text after its last bracket")
    return found


def _filter(source: str, at: int, depth: int) -> tuple[Filter, int]:
    if source[at:at + 1] != "(" or depth > 20:
        raise ValueError("a filter must be such as (&(objectClass=person)(mail=*))")
    sign = source[at + 1:at + 2]
    if sign in ("&", "|", "!"):
        parts, at = [], at + 2
        while source[at:at + 1] == "(":
            part, at = _filter(source, at, depth + 1)
            parts.append(part)
        if source[at:at + 1] != ")" or not parts or sign == "!" and len(parts) != 1:
            raise ValueError("a filter has a wrong bracket")
        return Filter(tlv({"&": 0xA0, "|": 0xA1, "!": 0xA2}[sign], *(part.raw for part in parts)), frozenset().union(*(part.attributes for part in parts))), at + 1
    end = source.find(")", at)
    match = re.fullmatch(r"([A-Za-z][A-Za-z0-9-]*)(?::([0-9.]+|[A-Za-z][A-Za-z0-9-]*))?(:=|>=|<=|~=|=)(.*)", source[at + 1:end], re.S | re.A) if end > 0 else None
    if match is None or bool(match[2]) and match[3] != ":=":
        raise ValueError("a filter must be such as (&(objectClass=person)(mail=*))")
    name, rule, sign, raw = match[1], match[2], match[3], match[4]
    if sign == ":=":
        out = tlv(0xA9, text(rule, 0x81) if rule else b"", text(name, 0x82), tlv(0x83, _value(raw)))
    elif sign != "=":
        out = tlv({">=": 0xA5, "<=": 0xA6, "~=": 0xA8}[sign], text(name), tlv(OCTETS, _value(raw)))
    elif raw == "*":
        out = text(name, 0x87)
    elif "*" in raw:
        first, *middle, last = raw.split("*")
        rows = [*([tlv(0x80, _value(first))] if first else []), *(tlv(0x81, _value(part)) for part in middle if part), *([tlv(0x82, _value(last))] if last else [])]
        if not rows:
            raise ValueError("a filter has only * in a value")
        out = tlv(0xA4, text(name), tlv(SEQUENCE, *rows))
    else:
        out = tlv(0xA3, text(name), tlv(OCTETS, _value(raw)))
    return Filter(out, frozenset([name])), end + 1
