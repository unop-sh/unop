"""connection:snmp reads and sets values of network devices. trigger:snmp-trap starts a run for each permitted trap.

The target is snmp://HOST/OID with the OID as numbers, thus the policy sees exactly the value that the device gets.
"""

import asyncio
import ipaddress
import re
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from fnmatch import fnmatchcase
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Dispatch, Json, Request, Response, Risk
from unop.defaults.secrets import LocalSecretProvider, Redactor
from unop.policy import split

from . import wire
from .wire import Engine, Pdu, SnmpError, User

OID = re.compile(r"[012](?:\.(?:0|[1-9]\d{0,9})){1,127}", re.A)
CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
MAX_ROWS, MAX_LIMIT, BULK = 1000, 20000, 25
TRY_S = 2.0  # UDP loses packets: a read asks again after this time
MAX_WAITING = 1000
UPTIME, TRAP = "1.3.6.1.2.1.1.3.0", "1.3.6.1.6.3.1.1.4.1.0"
TRAPS = {f"1.3.6.1.6.3.1.1.5.{number}": name for number, name in enumerate(("coldStart", "warmStart", "linkDown", "linkUp", "authenticationFailure", "egpNeighborLoss"), 1)}


class Login(NamedTuple):
    community: str
    user: User | None

    @property
    def hidden(self) -> list[str]:
        return [self.community] if self.user is None else [self.user.auth_password, self.user.priv_password]


def login(secret: str | None, version: str, auth: str) -> Login:
    """The community, or USER:AUTH_PASSWORD:AES_PASSWORD. Without the last part, a message is signed and not encrypted."""
    if not secret:
        raise SnmpError("a secret_ref is necessary: " + ("the community" if version == "2c" else "USER:AUTH_PASSWORD:AES_PASSWORD"))
    if version == "2c":
        return Login(secret, None)
    name, _, rest = secret.partition(":")
    first, _, second = rest.partition(":")
    if not 1 <= len(name.encode()) <= 32 or len(first) < 8 or second and len(second) < 8 or rest.endswith(":"):
        raise SnmpError("the secret for version 3 is USER:AUTH_PASSWORD:AES_PASSWORD, and each password has 8 characters or more")
    return Login("", User(name, auth, first, second))


def _settings(version: str, auth: str) -> None:
    if version not in ("3", "2c"):
        raise ValueError('version must be "3" or "2c"')
    if auth not in wire.HASHES:
        raise ValueError(f"auth must be one of {', '.join(wire.HASHES)}")


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class NoAnswer(Exception):
    """The device did not answer in time."""


class Link(asyncio.DatagramProtocol):
    """One UDP socket to one device. The operating system drops packets from a different address."""

    def __init__(self) -> None:
        self.answers: asyncio.Queue[bytes | Exception] = asyncio.Queue(100)
        self.engine = Engine()
        self.at = 0.0

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport: Any = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if not self.answers.full():
            self.answers.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        if not self.answers.full():
            self.answers.put_nowait(exc)

    async def _exchange(self, raw: bytes, accept: Callable[[bytes], Any], until: float, again: bool) -> Any:
        """Send, and return the first answer that accept() takes. Other packets are from an earlier question, or they are false."""
        problem: Exception | None = None
        while True:
            self.transport.sendto(raw)
            end = min(until, time.monotonic() + TRY_S) if again else until
            while (left := end - time.monotonic()) > 0:
                try:
                    data = await asyncio.wait_for(self.answers.get(), left)
                except TimeoutError:
                    break
                if isinstance(data, Exception):
                    raise NoAnswer(f"{type(data).__name__}: no device answers at this address")
                try:
                    if (found := accept(data)) is not None:
                        return found
                except SnmpError as error:
                    problem = error  # keep it for the person, and wait: a false packet must not end the request
            if time.monotonic() >= until:
                raise NoAnswer(f"no valid answer: {problem}" if problem else "no answer in time. The address, the community or user, or a firewall can be wrong")

    async def ask(self, who: Login, build: Callable[[int], bytes], until: float, again: bool) -> Pdu:
        """again=False: send only one time, because the request changes something."""
        number = secrets.randbelow(2**31 - 1) + 1
        body = build(number)
        if who.user is None:
            def plain(data: bytes) -> Pdu | None:
                community, found = wire.unpack2(data)
                return found if found.kind == wire.RESPONSE and found.id == number and community == who.community.encode() else None

            found: Pdu = await self._exchange(wire.pack2(who.community, body), plain, until, again)
            return found
        user = who.user
        if not self.engine.id:
            await self._discover(user, until)
        for attempt in range(2):
            engine = self.engine._replace(time=self.engine.time + int(time.monotonic() - self.at))

            def signed(data: bytes) -> Any:
                reply = wire.unpack3(data, user)
                if reply.number != number:
                    return None
                if reply.pdu.kind == wire.REPORT:
                    return reply
                return reply if reply.pdu.id == number and reply.engine.id == engine.id and reply.pdu.kind == wire.RESPONSE else None

            reply = await self._exchange(wire.pack3(number, body, engine, user), signed, until, again)
            if reply.pdu.kind != wire.REPORT:
                return reply.pdu  # type: ignore[no-any-return]
            reason = reply.pdu.values[0].oid if reply.pdu.values else ""
            if reason != wire.OUTSIDE_WINDOW or attempt:  # a report says that the device did nothing
                raise SnmpError(wire.STATS.get(reason, "the device refused the message"))
            self.engine, self.at = reply.engine, time.monotonic()
        raise AssertionError("the loop returns or raises")

    async def _discover(self, user: User, until: float) -> None:
        number = secrets.randbelow(2**31 - 1) + 1

        def report(data: bytes) -> Engine | None:
            reply = wire.unpack3(data, user)
            return reply.engine if reply.number == number and reply.pdu.kind == wire.REPORT and reply.engine.id else None

        self.engine = await self._exchange(wire.pack3(number, wire.pdu(wire.GET, number, []), Engine(), None), report, until, True)
        self.at = time.monotonic()


class Snmp:
    """The table [plugins.snmp]. version: "3" or "2c". auth: the hash of version 3. AES has 128 bits (RFC 3826).

    GET and WALK read. SET changes one value: value=..., type=... Its answer has the value from before, for the undo handler.
    """

    idempotent = False  # a second SET would give the new value as the value from before
    operations = ("GET", "WALK", "SET")

    def __init__(self, *, version: str = "3", auth: str = "sha256", allow_insecure_snmp: bool = False) -> None:
        _settings(version, auth)
        self._version, self._auth, self._insecure = version, auth, allow_insecure_snmp

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict(raw.args)
        if op not in self.operations:
            raise BlockedRequest(f"{where} the SNMP operations are {', '.join(self.operations)}")
        base, name = _base(raw.target)
        name = name.removeprefix(".")
        try:
            if not OID.fullmatch(name):
                raise ValueError("write the OID as numbers, for example 1.3.6.1.2.1.1.5.0")
            wire.oid(name)
            known = {"GET": set(), "WALK": {"limit"}, "SET": {"value", "type"}}[op]
            if unknown := sorted(args.keys() - known):
                raise ValueError(f"{op} does not take {unknown[0]}")
            if op == "SET":
                if args.keys() != known:
                    raise ValueError("SET needs value and type")
                wire.encode(str(args["type"]), args["value"])
            elif type(limit := args.get("limit", MAX_ROWS)) is not int or not 1 <= limit <= MAX_LIMIT:
                raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        except ValueError as error:
            raise BlockedRequest(f"{where} {error}") from None
        return raw._replace(op=op, target=f"{base}/{name}", args=args)

    def classify(self, req: Request) -> Risk:
        return "mutate" if req.op.upper() == "SET" else "read"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        base, name = _base(req.target)
        parts = urlsplit(base)
        until = time.monotonic() + max(0.5, timeout_s - 1)
        clean: Callable[[str], str] = Redactor([secret or ""]).redact
        sent = False
        try:
            who = login(secret, self._version, self._auth)
            clean = Redactor([item for item in (secret or "", *who.hidden) if item]).redact
            host = parts.hostname or ""
            if who.user is None and not self._insecure and not _loopback(host):
                raise SnmpError("version 2c sends the community as plain text. Use version 3. For your own network, the operator can set allow_insecure_snmp = true"
                                " in [plugins.snmp] of policy.toml")
            transport, link = await asyncio.get_running_loop().create_datagram_endpoint(Link, remote_addr=(host, parts.port or 161))
            try:
                if req.op == "GET":
                    body = await self._get(link, who, name, until)
                elif req.op == "WALK":
                    body = await self._walk(link, who, name, int(str(req.args.get("limit", MAX_ROWS))), until)
                else:
                    before = await self._get(link, who, name, until)
                    raw = wire.encode(str(req.args["type"]), req.args["value"])
                    sent = True
                    try:
                        _good(await link.ask(who, lambda number: wire.pdu(wire.SET, number, [name], values=[raw]), min(until, time.monotonic() + max(TRY_S, (until - time.monotonic()) / 2)), False))
                    except NoAnswer:  # the packet or its answer is lost: look at the value
                        try:
                            now = await self._get(link, who, name, until)
                        except SnmpError as error:  # this answer is about the read, not about the change
                            raise NoAnswer(f"the answer to the change is lost, and the check failed: {error}") from None
                        if now != _sent(name, raw):
                            raise
                    body = {**_sent(name, raw), "before": before}
            finally:
                transport.close()
            return Response("", "applied", None, body)
        except SnmpError as error:
            return Response("", "none", None, clean(str(error)))
        except NoAnswer as error:
            return Response("", "unknown" if sent else "none", None, clean(str(error)))
        except OSError as error:
            return Response("", "unknown" if sent else "none", None, clean(f"{type(error).__name__}: no connection"))

    async def _get(self, link: Link, who: Login, name: str, until: float) -> dict[str, Any]:
        reply = _good(await link.ask(who, lambda number: wire.pdu(wire.GET, number, [name]), until, True))
        if len(reply.values) != 1 or reply.values[0].oid != name:
            raise SnmpError("the device answered with a different OID")
        return reply.values[0].row()

    async def _walk(self, link: Link, who: Login, name: str, limit: int, until: float) -> dict[str, Any]:
        """All values below name, and never one outside of it: the policy permitted only this part of the tree."""
        rows: list[Json] = []
        at, order = name, _numbers(name)
        while True:
            here = at
            reply = _good(await link.ask(who, lambda number: wire.pdu(wire.BULK, number, [here], index=BULK), until, True))
            if not reply.values:
                return {"values": rows, "complete": True}
            for row in reply.values:
                if row.type == "end" or not row.oid.startswith(name + "."):
                    return {"values": rows, "complete": True}
                if (number := _numbers(row.oid)) <= order:
                    raise SnmpError("the device repeats its values, thus a walk would not end")
                if len(rows) == limit:
                    return {"values": rows, "complete": False}
                at, order = row.oid, number
                rows.append(row.row())


def _numbers(name: str) -> list[int]:
    return [int(part) for part in name.split(".")]


def _sent(name: str, raw: bytes) -> dict[str, Any]:
    """The value of a SET as a GET would show it."""
    tag, start, end = wire.Cursor(raw).next()
    return wire.decode(name, tag, raw[start:end]).row()


def _good(reply: Pdu) -> Pdu:
    if reply.status:
        raise SnmpError(f"the device refused: {wire.ERRORS[reply.status] if 0 < reply.status < len(wire.ERRORS) else reply.status}")
    return reply


def _base(url: str) -> tuple[str, str]:
    try:
        base, name = split(url)
    except ValueError as error:
        raise BlockedRequest(str(error)) from None
    if not base.startswith("snmp://") or "@" in base:
        raise BlockedRequest("base_url must be snmp://HOST or snmp://HOST:PORT. The user is in the secret")
    return base, name


class TrapTrigger:
    """The table [plugins.snmp-trap]. It permits a trap from an address in sources, with the correct community or user, and with an OID in traps."""

    def __init__(self, *, listen: str = "127.0.0.1:1162", sources: Sequence[str] = (), traps: Sequence[str] = (), version: str = "3", auth: str = "sha256",
                 secret_ref: str = "") -> None:
        _settings(version, auth)
        for name, value in (("sources", sources), ("traps", traps)):
            if isinstance(value, str) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{name} must be a list of texts")
        if bad := [item for item in traps if not re.fullmatch(r"[\d.]+\*?", item, re.A)]:
            raise ValueError(f"traps: {bad[0]} is not an OID, or an OID with .* at its end")
        if secret_ref and not secret_ref.startswith(("env://", "file://")):
            raise ValueError("secret_ref must be env://NAME or file:///path")
        parts = urlsplit(f"//{listen}")
        if not parts.hostname or parts.username or parts.path:
            raise ValueError("listen must be HOST:PORT")
        self._host, self._port = parts.hostname, parts.port or 162
        self._sources = [ipaddress.ip_network(item) for item in sources]
        if not _loopback(self._host) and not sources:
            raise ValueError("sources is necessary, because other computers can send to this address: write the addresses of the devices, such as [\"10.0.5.0/24\"]")
        self._traps, self._version, self._auth, self._ref = tuple(traps), version, auth, secret_ref
        self._clocks: dict[bytes, tuple[int, int, float]] = {}
        self._lost = 0

    def known(self, address: str) -> bool:
        ip = ipaddress.ip_address(address.partition("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return any(ip in network for network in self._sources) if self._sources else ip.is_loopback

    def open(self, data: bytes, who: Login) -> tuple[dict[str, Json] | None, bytes | None]:
        """Return the event, or None if the settings do not want it, and the answer to an inform. Raise SnmpError if the message is not permitted."""
        answer = None
        if who.user:
            if wire.version(data) != 3:
                raise SnmpError("the message is not version 3")
            message = wire.unpack3(data, who.user)
            found = message.pdu
            if found.kind == wire.TRAP2:
                self._fresh(message.engine)
        else:
            community, found = wire.unpack2(data)
            if not secrets.compare_digest(community, who.community.encode()):
                raise SnmpError("the community is not correct")
            if found.kind == wire.INFORM:
                start = wire.Cursor(data).inside()
                start.number()
                start.take(wire.OCTETS)
                answer = wire.pack2(who.community, bytes([wire.RESPONSE]) + data[start.at + 1:start.end])  # the same content with a different type
        if found.kind not in (wire.TRAP1, wire.TRAP2) and answer is None:
            raise SnmpError("the message is not a trap" + (". unop does not support an inform of version 3: let the device send traps" if found.kind in (wire.INFORM, wire.GET) else ""))
        values = {value.oid: value for value in reversed(found.values)}
        name = str(values[TRAP].value) if TRAP in values else ""
        if not name:
            raise SnmpError("the trap has no OID")
        if self._traps and not any(fnmatchcase(name, pattern) for pattern in self._traps):
            return None, answer
        return {"trap": name, "name": TRAPS.get(name), "uptime": values[UPTIME].value if UPTIME in values else None,
                "values": [value.row() for value in found.values if value.oid not in (UPTIME, TRAP)]}, answer

    def _fresh(self, engine: Engine) -> None:
        """RFC 3414, 3.2: refuse a message that somebody recorded and sends again. shortcut: the first message of a device after a start is accepted as it is."""
        now = time.monotonic()
        if old := self._clocks.get(engine.id):
            boots, seconds, at = old
            if engine.boots < boots or engine.boots == boots and engine.time < seconds + int(now - at) - wire.WINDOW_S:
                raise SnmpError("the message is too old. Somebody can have recorded it")
            if (engine.boots, engine.time) <= (boots, seconds):
                return
        self._clocks[engine.id] = engine.boots, engine.time, now

    async def listen(self, dispatch: Dispatch) -> None:
        """Start one run for each permitted trap, one after the other."""
        try:
            who = login(LocalSecretProvider().resolve(self._ref, origin="") if self._ref else None, self._version, self._auth)
        except SnmpError as error:
            raise ValueError(f"[plugins.snmp-trap]: {error}") from None
        waiting: asyncio.Queue[dict[str, Json]] = asyncio.Queue(MAX_WAITING)
        clean = Redactor(item for item in who.hidden if item).redact
        outer = self

        class Datagrams(asyncio.DatagramProtocol):
            def connection_made(self, transport: asyncio.BaseTransport) -> None:
                self.transport: Any = transport

            def datagram_received(self, data: bytes, addr: Any) -> None:
                sender = str(addr[0])
                if not outer.known(sender):
                    return _say(f"refused {sender}: it is not in sources")
                try:
                    event, answer = outer.open(data, who)
                    if event:
                        waiting.put_nowait(event | {"sender": sender})
                    if answer:  # after the queue has it: without an answer, the device sends it again
                        self.transport.sendto(answer, addr)
                except SnmpError as error:
                    _say(clean(f"refused a message from {sender}: {error}"))
                except asyncio.QueueFull:
                    outer._lost += 1
                    if outer._lost in (1, 10) or outer._lost % 100 == 0:
                        _say(f"{outer._lost} traps had no run: {MAX_WAITING} already wait. Use fewer traps in [plugins.snmp-trap]")

        try:
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Datagrams, local_addr=(self._host, self._port))
        except PermissionError:
            raise SnmpError(f"this user cannot open port {self._port}. Use a port above 1023, and let the devices or the firewall send the traps there") from None
        except OSError as error:
            raise SnmpError(f"{self._host}:{self._port}: {error.strerror or error}") from None
        try:
            while True:
                if (await dispatch(await waiting.get())).get("state") == "REFUSED":  # the code changed after the acceptance, or a wrong file
                    raise SnmpError("the workflow did not start. See the output of the run")
        finally:
            transport.close()


def _say(text: str) -> None:
    print(f"snmp-trap: {CONTROL.sub(' ', text)[:500]}", file=sys.stderr, flush=True)


__all__ = ["Snmp", "SnmpError", "TrapTrigger"]
