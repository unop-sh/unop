"""Syslog for unop: RFC 5424 messages over UDP (RFC 5426), TCP (RFC 6587), and TLS (RFC 5425). Only the standard library.

One class is the trigger and the event sink, because both get the table [plugins.syslog].
"""

import asyncio
import contextlib
import datetime
import ipaddress
import os
import re
import socket
import ssl
import sys
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from unop.contracts import Dispatch, Json
from unop.defaults.approval import added_driver

FACILITIES = ("kern", "user", "mail", "daemon", "auth", "syslog", "lpr", "news", "uucp", "cron", "authpriv", "ftp", "ntp", "audit", "alert", "clock",
              *(f"local{number}" for number in range(8)))
SEVERITIES = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
PORTS = {"udp": 514, "tcp": 601, "tls": 6514}
SD_ID = "unop@32473"  # RFC 5612: the enterprise number for examples. unop has no number of its own
CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
HEAD = re.compile(r"<(0|[1-9]\d{0,2})>1 (\S{1,64}) ([!-~]{1,255}) ([!-~]{1,48}) ([!-~]{1,128}) ([!-~]{1,32}) ")
ELEMENT = re.compile(r'\[([^\s=\]"\x00-\x20\x7f-\U0010ffff]{1,32})((?: [^\s=\]"\x00-\x20\x7f-\U0010ffff]{1,32}="(?:[^"\\\]]|\\.)*")*)\]', re.S)
PARAM = re.compile(r' ([^=]+)="((?:[^"\\\]]|\\.)*)"', re.S)
MAX_BYTES = 8192  # RFC 5425: a receiver should accept 8192
MAX_WAITING = 1000  # messages that wait for their run
MAX_CLIENTS = 100
IDLE_S = 600.0
SINK_S = 8.0  # the kernel gives a sink 10 s for one event
ALIASES = {"approval.requested": ("call.WAITING_APPROVAL",), "step.failed": ("attempt.FAILED_CLEAN", "attempt.FAILED_DIRTY")}
EVENTS = ("approval.*", "run.*", "control.*", "step.failed", "call.APPLIED")
WORSE = {"run.FAILED": 3, "step.failed": 4, "control.kill": 2, "approval.requested": 5}  # all others: 6


class SyslogError(Exception):
    """The trigger stops, or the log server did not get the event."""


class Address(NamedTuple):
    scheme: str
    host: str
    port: int


def parse(raw: bytes) -> dict[str, Json]:
    """Return the parts of one RFC 5424 message. Raise ValueError if it is not one."""
    text = raw.decode("utf-8", errors="replace").rstrip("\r\n\x00")
    head = HEAD.match(text)
    if head is None or int(head[1]) > 191:
        raise ValueError("not an RFC 5424 message" + (". It looks like the older RFC 3164: a relay such as rsyslog can convert it" if re.match(r"<\d{1,3}>(?!1 )", text) else ""))
    data: dict[str, Json] = {}
    at = head.end()
    if text[at:at + 1] == "-":
        at += 1
    else:
        while element := ELEMENT.match(text, at):
            values: dict[str, Any] = {}
            for name, value in PARAM.findall(element[2]):
                value = re.sub(r'\\(["\\\]])', r"\1", value)
                values[name] = [*(old if isinstance(old, list) else [old]), value] if (old := values.get(name)) is not None else value
            if element[1] in data:
                raise ValueError("structured data has one ID two times")
            data[element[1]] = values
            at = element.end()
        if not data:
            raise ValueError("the structured data is not valid")
    if text[at:at + 1] not in ("", " "):
        raise ValueError("the structured data is not valid")
    facility, severity = divmod(int(head[1]), 8)
    fields = [None if value == "-" else value for value in head.groups()[1:]]
    return {"facility": FACILITIES[facility], "severity": SEVERITIES[severity], "level": severity,
            **dict(zip(("timestamp", "host", "app", "procid", "msgid"), fields)), "data": data, "message": text[at + 1:].removeprefix("\ufeff")}


def build(severity: int, facility: int, app: str, host: str, msgid: str, data: Mapping[str, str], message: str, at: float | None = None) -> bytes:
    """One RFC 5424 message. A line break in a value becomes a space, because some receivers end a message there."""
    def escaped(value: str) -> str:
        return re.sub(r'(["\\\]])', r"\\\1", CONTROL.sub(" ", value))

    def name(value: str, size: int) -> str:
        return re.sub(r"[^!-~]", "-", value)[:size] or "-"

    when = datetime.datetime.fromtimestamp(at, datetime.UTC) if at else datetime.datetime.now(datetime.UTC)
    elements = f"[{SD_ID}" + "".join(f' {key}="{escaped(value)}"' for key, value in data.items()) + "]"
    head = f"<{facility * 8 + severity}>1 {when.isoformat(timespec='milliseconds').replace('+00:00', 'Z')} {name(host, 255)} {name(app, 48)} {os.getpid()} {name(msgid, 32)} {elements}"
    return f"{head} \ufeff{CONTROL.sub(' ', message)}".encode()


async def read(reader: asyncio.StreamReader, cap: int) -> bytes | None:
    """The next message of a stream. It has its size in front, or a line break at its end (RFC 6587). None: the sender closed."""
    first = await reader.read(1)
    while first in (b"\n", b"\r", b"\x00"):
        first = await reader.read(1)
    if not first:
        return None
    if first == b"<":
        return first + (await reader.readuntil(b"\n")).rstrip(b"\r\n")
    digits = first + (await reader.readuntil(b" "))[:-1]
    if not re.fullmatch(rb"[1-9]\d{0,8}", digits):
        raise ValueError("neither a size nor a message")
    if int(digits) > cap:
        raise ValueError(f"a message of {int(digits)} bytes. The limit is {cap}: set max_bytes in [plugins.syslog]")
    return await reader.readexactly(int(digits))


class Syslog:
    """The table [plugins.syslog]. The constructor opens nothing.

    Trigger: listen, sources, severity, facilities, hosts, apps, cert_file, key_file, client_ca_file, max_bytes.
    Event sink: url, events, facility, app, ca_file, and cert_file with key_file for a log server that asks for a certificate.
    """

    def __init__(self, *, listen: str = "", sources: Sequence[str] = (), severity: str = "warning", facilities: Sequence[str] = (), hosts: Sequence[str] = (),
                 apps: Sequence[str] = (), max_bytes: int = MAX_BYTES, cert_file: str = "", key_file: str = "", client_ca_file: str = "",
                 url: str = "", events: Sequence[str] = EVENTS, facility: str = "local0", app: str = "unop", ca_file: str = "") -> None:
        for name, value in (("sources", sources), ("facilities", facilities), ("hosts", hosts), ("apps", apps), ("events", events)):
            if isinstance(value, str) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{name} must be a list of texts")
        if severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
        if unknown := sorted({facility, *facilities} - set(FACILITIES)):
            raise ValueError(f"there is no facility {unknown[0]}. The facilities are {', '.join(FACILITIES)}")
        if type(max_bytes) is not int or not 480 <= max_bytes <= 65536:
            raise ValueError("max_bytes must be between 480 and 65536")
        self._listen, self._url = (_address(name, value) if value else None for name, value in (("listen", listen), ("url", url)))
        self._sources = [ipaddress.ip_network(item) for item in sources]
        if self._listen and not _loopback(self._listen.host) and not sources:
            raise ValueError("sources is necessary, because other computers can send to this address: write the addresses of the senders, such as [\"10.0.5.0/24\"]")
        if self._listen and self._listen.scheme == "tls" and not (cert_file and key_file):
            raise ValueError("listen with tls:// needs cert_file and key_file")
        if client_ca_file and self._listen and self._listen.scheme != "tls":
            raise ValueError("client_ca_file needs listen with tls://")
        self._level, self._facilities, self._hosts, self._apps, self._max = SEVERITIES.index(severity), tuple(facilities), tuple(hosts), tuple(apps), max_bytes
        self._cert, self._key, self._clients, self._ca = (os.path.expanduser(path) for path in (cert_file, key_file, client_ca_file, ca_file))
        self._events, self._facility, self._app = tuple(events), FACILITIES.index(facility), app
        self._lost = 0

    # The trigger

    def wanted(self, event: Mapping[str, Any]) -> bool:
        """severity and each list must permit the message. An empty list permits all values."""
        return bool(event["level"] <= self._level and (not self._facilities or event["facility"] in self._facilities)
                    and all(not patterns or any(fnmatchcase(event[key] or "", pattern) for pattern in patterns)
                            for key, patterns in (("host", self._hosts), ("app", self._apps))))

    def known(self, address: str) -> bool:
        ip = ipaddress.ip_address(address.partition("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return any(ip in network for network in self._sources) if self._sources else ip.is_loopback

    def take(self, raw: bytes, sender: str, waiting: asyncio.Queue[dict[str, Json]]) -> None:
        """Put a message that the settings permit into the queue. A full queue drops it, and the operator sees the number."""
        try:
            event = parse(raw)
        except ValueError as error:
            return _say(f"refused a message from {sender}: {error}")
        if not self.wanted(event):
            return
        try:
            waiting.put_nowait(event | {"sender": sender})
        except asyncio.QueueFull:
            self._lost += 1
            if self._lost in (1, 10) or self._lost % 100 == 0:
                _say(f"{self._lost} messages had no run: {MAX_WAITING} already wait. Use a smaller severity, hosts, or apps")

    async def listen(self, dispatch: Dispatch) -> None:
        """Start one run for each permitted message, one after the other."""
        if self._listen is None:
            raise ValueError('set listen in [plugins.syslog], for example "udp://127.0.0.1:5514"')
        waiting: asyncio.Queue[dict[str, Json]] = asyncio.Queue(MAX_WAITING)
        scheme, host, port = self._listen
        clients: set[asyncio.Task[Any]] = set()

        async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            sender = str((writer.get_extra_info("peername") or ("?",))[0])
            task = asyncio.current_task()
            assert task
            try:
                if len(clients) >= MAX_CLIENTS:
                    return _say(f"refused {sender}: {MAX_CLIENTS} connections are open")
                clients.add(task)
                if not self.known(sender):
                    return _say(f"refused {sender}: it is not in sources")
                while (raw := await asyncio.wait_for(read(reader, self._max), IDLE_S)) is not None:
                    self.take(raw, sender, waiting)
            except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as error:
                _say(f"closed the connection of {sender}: {'the message is too long' if isinstance(error, asyncio.LimitOverrunError) else 'a message has no end' if isinstance(error, EOFError) else error}")
            except (OSError, TimeoutError):
                pass  # the sender is gone, or it sent nothing for a long time
            finally:
                clients.discard(task)
                writer.close()

        outer = self

        class Datagrams(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: Any) -> None:
                if not outer.known(str(addr[0])):
                    return _say(f"refused {addr[0]}: it is not in sources")
                if len(data) > outer._max:
                    return _say(f"refused a message of {len(data)} bytes from {addr[0]}. The limit is {outer._max}: set max_bytes in [plugins.syslog]")
                outer.take(data, str(addr[0]), waiting)

        try:
            if scheme == "udp":
                transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Datagrams, local_addr=(host, port))
                stop = transport.close
            else:
                server = await asyncio.start_server(client, host, port, ssl=self._server_tls() if scheme == "tls" else None, limit=self._max)
                stop = server.close
        except PermissionError:
            raise SyslogError(f"this user cannot open port {port}. Use a port above 1023, and send the messages there") from None
        except OSError as error:
            raise SyslogError(f"{scheme}://{host}:{port}: {error.strerror or error}") from None
        try:
            while True:
                if (await dispatch(await waiting.get())).get("state") == "REFUSED":  # the code changed after the acceptance, or a wrong file
                    raise SyslogError("the workflow did not start. See the output of the run")
        finally:
            stop()
            for task in list(clients):
                task.cancel()

    def _server_tls(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self._cert, self._key)
        if self._clients:
            context.load_verify_locations(self._clients)
            context.verify_mode = ssl.CERT_REQUIRED
        return context

    # The event sink

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        name = next((alias for alias, types in ALIASES.items() if event_type in types), event_type)
        if not any(event_type in ALIASES.get(pattern, ()) or fnmatchcase(event_type, pattern) or fnmatchcase(name, pattern) for pattern in self._events):
            return
        if self._url is None:
            raise ValueError('set url in [plugins.syslog], for example "tls://logs.example.com:6514"')
        request: Any = payload.get("request")
        # Only the operation and the target: the arguments can have personal data, and they stay in the journal.
        found = {"event": name, "seq": seq, **{key: payload.get(key) for key in ("run_id", "workflow", "step", "approval", "actor", "error")},
                 "action": f"{request['op']} {request['target']}" if isinstance(request, dict) else None, "driver": added_driver(request)}
        data = {key: str(value)[:1000] for key, value in found.items() if value not in (None, "")}
        text = " ".join([name, *(f"{key}={data[key]}" for key in ("workflow", "step", "action", "error") if key in data)])
        at = payload.get("at")
        raw = build(WORSE.get(name, 6), self._facility, self._app, socket.gethostname(), name, data, text, at if isinstance(at, float) else None)
        try:
            async with asyncio.timeout(SINK_S):
                await self._send(raw)
        except ssl.SSLCertVerificationError as error:
            raise SyslogError(f"the certificate of the log server is not valid: {error.verify_message}. For a private CA, set ca_file in [plugins.syslog]") from None
        except OSError as error:  # TimeoutError is an OSError
            raise SyslogError(f"the log server did not get the event: {type(error).__name__}") from None

    async def _send(self, raw: bytes) -> None:
        """shortcut: one connection for each event, a connection that stays open when a run has thousands of events."""
        assert self._url
        scheme, host, port = self._url
        if scheme == "udp":
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=(host, port))
            transport.sendto(raw)
            return transport.close()
        context = None
        if scheme == "tls":
            context = ssl.create_default_context(cafile=self._ca or None)
            if self._cert:
                context.load_cert_chain(self._cert, self._key or None)
        _, writer = await asyncio.open_connection(host, port, ssl=context)
        try:
            writer.write(f"{len(raw)} ".encode() + raw)
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


def _address(name: str, value: str) -> Address:
    parts = urlsplit(value)
    if parts.scheme not in PORTS or not parts.hostname or parts.username or parts.path.strip("/") or parts.query or parts.fragment:
        raise ValueError(f"{name} must be udp://HOST:PORT, tcp://HOST:PORT, or tls://HOST:PORT")
    return Address(parts.scheme, parts.hostname, parts.port or PORTS[parts.scheme])


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _say(text: str) -> None:
    print(f"syslog: {CONTROL.sub(' ', text)[:500]}", file=sys.stderr, flush=True)
