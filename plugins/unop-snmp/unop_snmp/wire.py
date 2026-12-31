"""The messages of SNMP: the part of ASN.1 BER that they use, version 2c (RFC 3416), and version 3 with its user security (RFC 3414, 3826, 7860)."""

import functools
import hashlib
import hmac
import re
import secrets
from collections.abc import Sequence
from typing import Any, NamedTuple

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
try:
    from cryptography.hazmat.decrepit.ciphers.modes import CFB  # its place from version 47
except ImportError:
    from cryptography.hazmat.primitives.ciphers.modes import CFB

INTEGER, OCTETS, NULL, OID, SEQUENCE = 0x02, 0x04, 0x05, 0x06, 0x30
GET, NEXT, RESPONSE, SET, TRAP1, BULK, INFORM, TRAP2, REPORT = 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7, 0xA8
TYPES = {"int": INTEGER, "string": OCTETS, "hex": OCTETS, "oid": OID, "ip": 0x40, "counter": 0x41, "gauge": 0x42, "ticks": 0x43, "opaque": 0x44, "counter64": 0x46}
NAMES = {tag: name for name, tag in reversed(TYPES.items())} | {NULL: "null", 0x80: "missing", 0x81: "missing", 0x82: "end"}
ERRORS = ("noError", "tooBig", "noSuchName", "badValue", "readOnly", "genErr", "noAccess", "wrongType", "wrongLength", "wrongEncoding", "wrongValue", "noCreation",
          "inconsistentValue", "resourceUnavailable", "commitFailed", "undoFailed", "authorizationError", "notWritable", "inconsistentName")
STATS = {"1.3.6.1.6.3.15.1.1.1.0": "the device does not support this security level: it can need a password for AES, or it has none",
         "1.3.6.1.6.3.15.1.1.2.0": "the time of the device does not agree", "1.3.6.1.6.3.15.1.1.3.0": "the device does not know this user",
         "1.3.6.1.6.3.15.1.1.4.0": "the engine ID is not correct", "1.3.6.1.6.3.15.1.1.5.0": "the password for the authentication, or auth in the settings, is not correct",
         "1.3.6.1.6.3.15.1.1.6.0": "the password for AES is not correct"}
OUTSIDE_WINDOW, UNKNOWN_ENGINE = "1.3.6.1.6.3.15.1.1.2.0", "1.3.6.1.6.3.15.1.1.4.0"
HASHES = {"md5": 12, "sha": 12, "sha224": 16, "sha256": 24, "sha384": 32, "sha512": 48}  # name: bytes of the code in a message
WINDOW_S = 150


class SnmpError(Exception):
    """The message is not valid, or the device refused it. The text has no secret."""


class Value(NamedTuple):
    oid: str
    type: str
    value: Any

    def row(self) -> dict[str, Any]:
        return {"oid": self.oid, "type": self.type, "value": self.value}


class Pdu(NamedTuple):
    kind: int
    id: int
    status: int  # BULK: the number of values that do not repeat
    more: int  # an error: the place of its value. BULK: the number of repetitions
    values: Sequence[Value]


class User(NamedTuple):
    name: str
    auth: str
    auth_password: str
    priv_password: str  # empty: the message is signed, and all can read it


class Engine(NamedTuple):
    id: bytes = b""
    boots: int = 0
    time: int = 0


# BER

def tlv(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = len(body)
    if size < 128:
        return bytes([tag, size]) + body
    length = size.to_bytes((size.bit_length() + 7) // 8)
    return bytes([tag, 128 | len(length)]) + length + body


def integer(value: int, tag: int = INTEGER) -> bytes:
    return tlv(tag, value.to_bytes(value.bit_length() // 8 + 1, signed=True) if value >= 0 else value.to_bytes((value + 1).bit_length() // 8 + 1, signed=True))


def oid(text: str) -> bytes:
    numbers = [int(part) for part in text.split(".")]
    if len(numbers) < 2 or numbers[0] > 2 or numbers[0] < 2 and numbers[1] > 39 or max(numbers) > 0xFFFFFFFF or len(numbers) > 128:
        raise ValueError(f"{text} is not an OID")
    out = b""
    for number in (numbers[0] * 40 + numbers[1], *numbers[2:]):
        part = bytes([number & 127])
        while number := number >> 7:
            part = bytes([128 | number & 127]) + part
        out += part
    return tlv(OID, out)


def _oid(raw: bytes) -> str:
    numbers, number = [], 0
    for index, byte in enumerate(raw):
        number = number << 7 | byte & 127
        if not byte & 128:
            numbers.append(number)
            number = 0
        elif index == len(raw) - 1 or number > 0xFFFFFFFF:
            raise SnmpError("an OID is not valid")
    if not numbers:
        return "0.0"  # some devices send an empty OID
    first = min(numbers[0] // 40, 2)
    return ".".join(map(str, (first, numbers[0] - first * 40, *numbers[1:])))


class Cursor:
    """Read one element after the other. Each length is checked, thus a wrong message gives SnmpError and nothing else."""

    def __init__(self, data: bytes, start: int = 0, end: int | None = None) -> None:
        self.data, self.at, self.end = data, start, len(data) if end is None else end

    def next(self) -> tuple[int, int, int]:
        """Return the tag, and the start and the end of the content."""
        if self.at + 2 > self.end:
            raise SnmpError("the message is too short")
        tag, size = self.data[self.at], self.data[self.at + 1]
        start = self.at + 2
        if size > 127:
            count = size & 127
            if not 1 <= count <= 4 or start + count > self.end:
                raise SnmpError("a length is not valid")
            size, start = int.from_bytes(self.data[start:start + count]), start + count
        if start + size > self.end:
            raise SnmpError("the message is too short")
        self.at = start + size
        return tag, start, self.at

    def take(self, wanted: int) -> bytes:
        tag, start, end = self.next()
        if tag != wanted:
            raise SnmpError(f"the message has the type {tag:#x} where {wanted:#x} must be")
        return self.data[start:end]

    def inside(self, wanted: int = SEQUENCE) -> "Cursor":
        tag, start, end = self.next()
        if tag != wanted:
            raise SnmpError(f"the message has the type {tag:#x} where {wanted:#x} must be")
        return Cursor(self.data, start, end)

    def number(self) -> int:
        raw = self.take(INTEGER)
        if not 1 <= len(raw) <= 9:
            raise SnmpError("a number is not valid")
        return int.from_bytes(raw, signed=True)


def encode(type: str, value: Any) -> bytes:
    """Raise ValueError if the value does not have the type."""
    tag = TYPES.get(type)
    if tag is None:
        raise ValueError(f"type must be one of {', '.join(TYPES)}")
    if type in ("int", "counter", "gauge", "ticks", "counter64"):
        low, high = (-2**31, 2**31 - 1) if type == "int" else (0, 2**64 - 1 if type == "counter64" else 2**32 - 1)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"the type {type} needs a number from {low} to {high}")
        return integer(value, tag)
    if not isinstance(value, str):
        raise ValueError(f"the type {type} needs a text")
    if type == "oid":
        return oid(value) if re.fullmatch(r"\d+(\.\d+)+", value, re.A) else _wrong(value, "an OID")
    if type == "ip":
        parts = value.split(".")
        return tlv(tag, bytes(map(int, parts))) if len(parts) == 4 and all(re.fullmatch(r"\d{1,3}", part, re.A) and int(part) < 256 for part in parts) else _wrong(value, "an IPv4 address")
    raw = value.encode() if type == "string" else bytes.fromhex(value.replace(":", " "))
    if len(raw) > 65000:
        raise ValueError("the value is too long")
    return tlv(tag, raw)


def _wrong(value: str, what: str) -> bytes:
    raise ValueError(f"{value[:100]} is not {what}")


def decode(name: str, tag: int, raw: bytes) -> Value:
    kind = NAMES.get(tag, f"tag-{tag}")
    if kind in ("int", "counter", "gauge", "ticks", "counter64"):
        if not 1 <= len(raw) <= 9:
            raise SnmpError("a number is not valid")
        return Value(name, kind, int.from_bytes(raw, signed=kind == "int"))
    if kind == "oid":
        return Value(name, kind, _oid(raw))
    if kind == "ip" and len(raw) == 4:
        return Value(name, kind, ".".join(map(str, raw)))
    if kind in ("null", "missing", "end"):
        return Value(name, kind, None)
    if tag == OCTETS:
        try:
            text = raw.decode()
            if all(character.isprintable() or character in "\r\n\t" for character in text):
                return Value(name, "string", text)
        except UnicodeDecodeError:
            pass
        return Value(name, "hex", raw.hex())
    return Value(name, kind, raw.hex())


# The request and the answer

def pdu(kind: int, number: int, names: Sequence[str], *, status: int = 0, index: int = 0, values: Sequence[bytes] = ()) -> bytes:
    rows = [tlv(SEQUENCE, oid(name), values[i] if values else tlv(NULL)) for i, name in enumerate(names)]
    return tlv(kind, integer(number), integer(status), integer(index), tlv(SEQUENCE, *rows))


def _rows(cursor: Cursor) -> list[Value]:
    rows = []
    while cursor.at < cursor.end:
        row = cursor.inside()
        name = _oid(row.take(OID))
        tag, start, end = row.next()
        rows.append(decode(name, tag, cursor.data[start:end]))
    return rows


def read_pdu(cursor: Cursor) -> Pdu:
    tag, start, end = cursor.next()
    inner = Cursor(cursor.data, start, end)
    if tag == TRAP1:  # RFC 3584: the trap of version 1 as a trap of version 2
        enterprise, agent = _oid(inner.take(OID)), inner.take(0x40)
        generic, specific = inner.number(), inner.number()
        uptime = decode("1.3.6.1.2.1.1.3.0", 0x43, inner.take(0x43))
        name = f"1.3.6.1.6.3.1.1.5.{generic + 1}" if 0 <= generic < 6 else f"{enterprise}.0.{specific}"
        return Pdu(tag, 0, 0, 0, [uptime, Value("1.3.6.1.6.3.1.1.4.1.0", "oid", name), *_rows(inner.inside()),
                                  *([Value("1.3.6.1.6.3.18.1.3.0", "ip", ".".join(map(str, agent)))] if len(agent) == 4 and any(agent) else [])])
    if tag not in (GET, NEXT, RESPONSE, SET, BULK, INFORM, TRAP2, REPORT):
        raise SnmpError("the message has no known request")
    return Pdu(tag, inner.number(), inner.number(), inner.number(), _rows(inner.inside()))


def pack2(community: str, body: bytes) -> bytes:
    return tlv(SEQUENCE, integer(1), tlv(OCTETS, community.encode()), body)


def version(data: bytes) -> int:
    return Cursor(data).inside().number()


def unpack2(data: bytes) -> tuple[bytes, Pdu]:
    """Return the community and the content of version 1 or 2c."""
    message = Cursor(data).inside()
    if message.number() not in (0, 1):
        raise SnmpError("the message is not version 1 or 2c")
    return message.take(OCTETS), read_pdu(message)


# Version 3

def _hash(name: str) -> str:
    return "sha1" if name == "sha" else name


@functools.lru_cache(16)
def _key(password: str, name: str) -> bytes:
    """RFC 3414, A.2: the hash of the password, repeated to 1 MiB."""
    raw = password.encode()
    return hashlib.new(_hash(name), (raw * (2**20 // len(raw) + 1))[:2**20], usedforsecurity=False).digest()


def local_key(password: str, name: str, engine: bytes) -> bytes:
    """A device never learns a key that is valid for a different device."""
    key = _key(password, name)
    return hashlib.new(_hash(name), key + engine + key, usedforsecurity=False).digest()


def _code(user: User, engine: bytes, message: bytes) -> bytes:
    return hmac.new(local_key(user.auth_password, user.auth, engine), message, _hash(user.auth)).digest()[:HASHES[user.auth]]


def _aes(user: User, engine: Engine, salt: bytes) -> Cipher[CFB]:
    key = local_key(user.priv_password, user.auth, engine.id)[:16]
    return Cipher(algorithms.AES(key), CFB(engine.boots.to_bytes(4) + engine.time.to_bytes(4) + salt))


def pack3(number: int, body: bytes, engine: Engine, user: User | None) -> bytes:
    """user=None: the question for the engine ID of the device. It has no name and no secret."""
    scoped = tlv(SEQUENCE, tlv(OCTETS, engine.id), tlv(OCTETS), body)
    salt = b""
    if user and user.priv_password:
        salt = secrets.token_bytes(8)
        cipher = _aes(user, engine, salt).encryptor()
        scoped = tlv(OCTETS, cipher.update(scoped) + cipher.finalize())
    flags = 4 | (1 | (2 if user.priv_password else 0) if user else 0)  # 4: the device can report a problem
    header = tlv(SEQUENCE, integer(number), integer(65507), tlv(OCTETS, bytes([flags])), integer(3))

    def message(code: bytes) -> bytes:
        security = tlv(SEQUENCE, tlv(OCTETS, engine.id), integer(engine.boots), integer(engine.time), tlv(OCTETS, user.name.encode() if user else b""), tlv(OCTETS, code), tlv(OCTETS, salt))
        return tlv(SEQUENCE, integer(3), header, tlv(OCTETS, security), scoped)

    return message(_code(user, engine.id, message(bytes(HASHES[user.auth])))) if user else message(b"")


class Signed(NamedTuple):
    number: int
    engine: Engine
    authentic: bool
    pdu: Pdu


def unpack3(data: bytes, user: User) -> Signed:
    """Check the signature and decrypt. A message without a signature has authentic=False, and only a report of a problem can be one."""
    message = Cursor(data).inside()
    if message.number() != 3:
        raise SnmpError("the message is not version 3")
    header = message.inside()
    number, _, flags, model = header.number(), header.number(), header.take(OCTETS), header.number()
    if len(flags) != 1 or model != 3:
        raise SnmpError("the message has a different security model")
    security = message.inside(OCTETS).inside()
    engine_id, boots, seconds, name = security.take(OCTETS), security.number(), security.number(), security.take(OCTETS)
    tag, start, end = security.next()
    salt = security.take(OCTETS)
    if tag != OCTETS or not 0 <= boots < 2**31 or not 0 <= seconds < 2**31:
        raise SnmpError("the security part is not valid")
    engine, signed, secret = Engine(engine_id, boots, seconds), bool(flags[0] & 1), bool(flags[0] & 2)
    if signed:
        if name != user.name.encode():
            raise SnmpError("the message is from a different user")
        if not hmac.compare_digest(data[start:end], _code(user, engine_id, data[:start] + bytes(end - start) + data[end:])):
            raise SnmpError("the signature of the message is not correct")
    if secret:
        if not signed or not user.priv_password or len(salt) != 8:
            raise SnmpError("the message has an encryption that the settings do not have")
        cipher = _aes(user, engine, salt).decryptor()
        content = Cursor(cipher.update(message.take(OCTETS)) + cipher.finalize()).inside()
    else:
        content = message.inside()
    content.take(OCTETS)
    content.take(OCTETS)
    found = read_pdu(content)
    if found.kind != REPORT and (not signed or user.priv_password and not secret):
        raise SnmpError("the message is not signed or not encrypted")
    return Signed(number, engine, signed, found)
