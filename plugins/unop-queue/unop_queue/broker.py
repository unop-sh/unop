"""What all brokers have in common: the operations, the limits, the trigger loop, and the event sink."""

import asyncio
import base64
import contextlib
import ipaddress
import json
import os
import re
import ssl
import sys
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatchcase
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Dispatch, Json, Request, Response, Risk
from unop.defaults.approval import added_driver
from unop.defaults.secrets import LocalSecretProvider, Redactor
from unop.policy import split

CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
HEADER = re.compile(r"[A-Za-z0-9_.-]{1,100}")
MAX_BYTES = 256 * 1024
MAX_READ = 100
MAX_WAIT_S = 25.0
OPEN_S = 30.0
BEAT_S = 10.0  # while a run works, the link tells the broker so often that the message is not lost
RETRY_S = (1.0, 60.0)
SINK_S = 8.0  # the kernel gives a sink 10 s for one event
ALIASES = {"approval.requested": ("call.WAITING_APPROVAL",), "step.failed": ("attempt.FAILED_CLEAN", "attempt.FAILED_DIRTY")}
EVENTS = ("approval.requested", "step.failed", "run.FAILED", "control.kill")


class Refused(Exception):
    """The broker said no, or the request cannot work. Nothing changed."""


def _plain(error: Exception) -> str:
    return "the broker closed the connection" if isinstance(error, EOFError) else f"{type(error).__name__}: {error}"


class QueueError(Exception):
    """The trigger stops. The text has no secret."""


class Message(NamedTuple):
    """data is None if the message is more than max_bytes. again: the broker sent it before.
    done(True) removes it from the queue. done(False) refuses it for all time."""
    topic: str
    data: bytes | None
    size: int
    headers: dict[str, str]
    id: str
    again: bool
    done: Callable[[bool], Awaitable[None]]

    def event(self, broker: str) -> dict[str, Json]:
        found: dict[str, Json] = {"broker": broker, "topic": self.topic, "id": self.id, "headers": {key: value for key, value in self.headers.items() if not key.startswith(":")}, "size": self.size}
        if self.data is None:
            return found | {"too_big": True}
        try:
            text = self.data.decode()
        except UnicodeDecodeError:
            return found | {"base64": base64.b64encode(self.data).decode()}
        with contextlib.suppress(ValueError, RecursionError):
            value = json.loads(text, parse_constant=_no_constant)
            if isinstance(value, (dict, list)):
                return found | {"json": value}
        return found | {"text": text}


async def nothing(good: bool) -> None:
    """For a message that needs no answer."""


class Login:
    """The address, the user, and the password of a broker, and a function that removes them from a text."""

    def __init__(self, url: str, secret: str | None, secure: bool) -> None:
        parts = urlsplit(url)
        self.host, self.port, self.secure = parts.hostname or "", parts.port, secure
        self.user, self.password = parts.username or "", secret or ""
        if secret and not self.user and ":" in secret:
            self.user, _, self.password = secret.partition(":")
        if CONTROL.search(self.user + self.password):
            raise Refused("the user or the password has a control character")
        self.clean: Callable[[str], str] = Redactor([item for item in (secret, self.password) if item]).redact

    @property
    def local(self) -> bool:
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return self.host == "localhost"


class Link:
    """One open connection to a broker."""

    async def publish(self, name: str, data: bytes, headers: Mapping[str, str], args: Mapping[str, Any], key: str) -> dict[str, Json]:
        """Return only after the broker has the message. Raise Refused if it certainly does not."""
        raise NotImplementedError

    async def peek(self, name: str, limit: int, wait_s: float) -> list[Message]:
        raise NotImplementedError

    async def consume(self, name: str, limit: int, wait_s: float) -> list[Message]:
        raise NotImplementedError

    async def subscribe(self, topics: Sequence[str]) -> None:
        raise NotImplementedError

    async def next(self) -> Message:
        """Wait for the next message of the trigger."""
        raise NotImplementedError

    async def alive(self, message: Message) -> None:
        """The run for this message still works."""

    async def close(self) -> None: ...


class ThreadLink(Link):
    """For a client library that blocks: all its calls are in one thread, one after the other."""
    refusals: tuple[type[Exception], ...] = ()
    errors: tuple[type[Exception], ...] = ()

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(1, "unop-queue")

    async def call[T](self, work: Callable[[], T]) -> T:
        def guarded() -> T:
            try:
                return work()
            except self.refusals as error:
                raise Refused(f"{type(error).__name__}: {error}") from None
            except self.errors as error:
                raise ConnectionError(f"{type(error).__name__}: {error}") from None
        return await asyncio.get_running_loop().run_in_executor(self._pool, guarded)

    def shut(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.call(self.shut), 5)
        self._pool.shutdown(wait=False, cancel_futures=True)


class Broker:
    """The table [plugins.<name>]. The constructor connects to nothing and reads no secret."""
    name = ""
    schemes: Mapping[str, bool] = {}  # the scheme of base_url, and whether it uses TLS
    extras: Mapping[str, Sequence[str]] = {}
    reserved: Set[str] = {"id"}  # headers that the driver sets
    idempotent = False
    operations: Sequence[str] = ("PUBLISH", "PEEK", "CONSUME")

    def __init__(self, *, url: str = "", topics: Sequence[str] = (), to: str = "", events: Sequence[str] = EVENTS, secret_ref: str | None = None, group: str = "unop",
                 existing: bool = False, max_bytes: int = MAX_BYTES, ca_file: str = "", insecure: bool = False) -> None:
        if isinstance(topics, str) or isinstance(events, str):
            raise ValueError("topics and events must be lists")
        if url:
            try:
                self._base(url)
            except (BlockedRequest, ValueError) as error:
                raise ValueError(f"url: {error}") from None
        for topic in topics:
            if problem := self.wrong(topic, listen=True):
                raise ValueError(f"topics: {topic!r}: {problem}")
        if to and (problem := self.wrong(to, listen=False)):
            raise ValueError(f"to: {problem}")
        if secret_ref is not None and not secret_ref.startswith(("env://", "file://")):
            raise ValueError("secret_ref must be env://NAME or file:///path")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group):
            raise ValueError("group must have only A-Z, a-z, 0-9, _ and -")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 64 * 1024 * 1024:
            raise ValueError("max_bytes must be between 1 and 67108864")
        self._url, self._topics, self._to, self._events, self._ref, self._group = url, list(topics), to, tuple(events), secret_ref, group
        self._existing, self._max, self._ca, self._insecure = existing, max_bytes, os.path.expanduser(ca_file), insecure

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        """Why this is not one topic, or for listen, not a pattern of the broker."""
        raise NotImplementedError

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        raise NotImplementedError

    # The connection

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict(raw.args)
        if op not in self.operations:
            raise BlockedRequest(f"{where} the {self.name} operations are {', '.join(self.operations)}")
        base, topic = self._base(raw.target)
        if problem := self.wrong(topic, listen=False):
            raise BlockedRequest(f"{where} {problem}")
        known = ("headers", *self.extras.get(op, ()), "json", "text", "base64") if op == "PUBLISH" else ("limit", "wait_s")
        if unknown := sorted(args.keys() - set(known)):
            raise BlockedRequest(f"{where} {op} does not take {', '.join(unknown)}. It has: {', '.join(known)}")
        if op == "PUBLISH":
            try:
                size = len(payload(args))
            except ValueError as error:
                raise BlockedRequest(f"{where} {error}") from None
            if size > self._max:
                raise BlockedRequest(f"{where} the message has {size} bytes. The limit is {self._max}: set max_bytes in [plugins.{self.name}]")
            headers = args.get("headers", {})
            if not isinstance(headers, dict) or not all(HEADER.fullmatch(key) and isinstance(value, str) and len(value) <= 4096 and not CONTROL.search(value) for key, value in headers.items()):
                raise BlockedRequest(f"{where} headers must be an object of short texts without a line break")
            if taken := self.reserved & {key.lower() for key in headers}:
                raise BlockedRequest(f"{where} the header {sorted(taken)[0]} belongs to unop")
            args = {name: args[name] for name in known if name in args}  # a person reads the approval from the left: the long content is last
        else:
            limit, wait = args.get("limit", 1), args.get("wait_s", 5)
            if type(limit) is not int or not 1 <= limit <= MAX_READ:
                raise BlockedRequest(f"{where} limit must be between 1 and {MAX_READ}")
            if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 <= wait <= MAX_WAIT_S:
                raise BlockedRequest(f"{where} wait_s must be between 0 and {MAX_WAIT_S:g}")
        return raw._replace(op=op, target=f"{base}/{topic}", args=args)

    def classify(self, req: Request) -> Risk:
        return "mutate" if req.op.upper() == "PUBLISH" else "read"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        base, topic = self._base(req.target)
        args: Any = req.args
        clean: Callable[[str], str] = Redactor([secret or ""]).redact
        sent = False
        try:
            login = self._login(base, secret)
            clean = login.clean
            async with asyncio.timeout(timeout_s):
                link = await self.open(login, timeout_s)
                try:
                    if req.op == "PUBLISH":
                        data = payload(args)
                        sent = True
                        body: Json = {"topic": topic, "size": len(data), **await link.publish(topic, data, args.get("headers", {}), args, external_key)}
                    else:
                        wait = min(float(args.get("wait_s", 5)), max(0.0, timeout_s - 3))
                        read = link.peek if req.op == "PEEK" else link.consume
                        found = await read(topic, args.get("limit", 1), wait)
                        if req.op == "CONSUME":
                            for message in found:
                                await message.done(message.data is not None)
                        body = {"messages": [message.event(self.name) for message in found]}
                finally:
                    await _close(link)
            return Response("", "applied", None, body)
        except Refused as error:
            return Response("", "none", None, clean(str(error))[:2000])
        except ssl.SSLCertVerificationError as error:
            return Response("", "none", None, clean(f"the certificate of the broker is not valid: {error.verify_message}. For a private CA, set ca_file in [plugins.{self.name}]"))
        except (OSError, EOFError, ValueError) as error:  # TimeoutError is an OSError
            return Response("", "unknown" if sent else "none", None, clean(_plain(error))[:2000])

    def _base(self, url: str) -> tuple[str, str]:
        try:
            base, topic = split(url)
        except ValueError as error:
            raise BlockedRequest(str(error)) from None
        if urlsplit(base).scheme not in self.schemes:
            raise BlockedRequest(f"base_url must start with {' or '.join(f'{scheme}://' for scheme in self.schemes)}")
        return base, topic

    def _login(self, base: str, secret: str | None) -> Login:
        login = Login(base, secret, self.schemes[urlsplit(base).scheme])
        if login.password and not login.secure and not login.local and not self._insecure:
            raise Refused(f"a secret needs TLS. For your own network, the operator can set allow_insecure_{self.name} = true in [plugins.{self.name}] of policy.toml")
        return login

    def tls(self, login: Login) -> ssl.SSLContext | None:
        if not login.secure:
            return None
        try:
            return ssl.create_default_context(cafile=self._ca or None)
        except OSError as error:
            raise Refused(f"ca_file {self._ca} is not a readable PEM certificate: {error.strerror or error}") from None

    # The trigger

    async def listen(self, dispatch: Dispatch) -> None:
        """Start one run for each message, one after the other. The message leaves the queue after its run stops, thus a crash loses nothing:
        the broker sends it again."""
        if not self._url or not self._topics:
            raise ValueError(f"set url and topics in [plugins.{self.name}]")
        seen: deque[str] = deque(maxlen=1000)
        started, wait = False, RETRY_S[0]
        while True:
            clean: Callable[[str], str] = str
            try:
                login = self._login(self._url, LocalSecretProvider().resolve(self._ref, origin=self._url) if self._ref else None)
                clean = login.clean
                link = await asyncio.wait_for(self.open(login, OPEN_S, listen=True), OPEN_S)
                try:
                    await asyncio.wait_for(link.subscribe(self._topics), OPEN_S)
                    started, wait = True, RETRY_S[0]
                    while True:
                        await self._handle(link, await link.next(), dispatch, seen)
                finally:
                    await _close(link)
            except (OSError, EOFError, ValueError, Refused) as error:
                text = clean(_plain(error))[:500]
                if not started:  # a wrong address or password must not repeat
                    raise QueueError(text) from None
                print(f"{self.name}: {text}. The next try is in {wait:g} s", file=sys.stderr, flush=True)
                await asyncio.sleep(wait)
                wait = min(wait * 2, RETRY_S[1])

    async def _handle(self, link: Link, message: Message, dispatch: Dispatch, seen: deque[str]) -> None:
        if message.data is None:
            print(f"{self.name}: refused a message of {message.size} bytes from {CONTROL.sub(' ', message.topic)[:200]}. The limit is {self._max}", file=sys.stderr, flush=True)
            return await message.done(False)
        key = f"{message.topic} {message.id}" if message.id else ""
        if message.again and key and key in seen:  # its run is complete, but the link broke before the answer
            return await message.done(True)
        run = asyncio.ensure_future(dispatch(message.event(self.name)))
        broken: Exception | None = None
        while not run.done():
            await asyncio.wait({run}, timeout=BEAT_S)
            if not run.done() and broken is None:
                try:
                    await link.alive(message)
                except (OSError, EOFError, Refused) as error:
                    broken = error
        if run.result().get("state") == "REFUSED":  # the code changed after the acceptance, or a wrong file: the message stays in the queue
            raise QueueError("the workflow did not start. The message is still at the broker. See the output of the run")
        seen.append(key)
        if broken:
            raise broken
        await message.done(True)

    # The event sink

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        name = next((name for name in self._events if event_type in ALIASES.get(name, ()) or fnmatchcase(event_type, name)), None)
        if name is None:
            return
        if not self._url or not self._to:
            raise QueueError(f"set url and to in [plugins.{self.name}]")
        secret = LocalSecretProvider().resolve(self._ref, origin=self._url) if self._ref else None
        title = next((alias for alias, types in ALIASES.items() if event_type in types), event_type)
        request: Any = payload.get("request")
        # Only the operation and the target: the arguments can have personal data, and they stay in the journal.
        event: dict[str, Any] = {"event": title, "seq": seq} | {key: payload.get(key) for key in ("run_id", "workflow", "step", "approval", "error", "at")}
        event["action"] = f"{request['op']} {request['target']}" if isinstance(request, dict) else None
        if driver := added_driver(request):
            event["driver"] = driver
        clean = Redactor([secret or "", (secret or "").partition(":")[2]]).redact
        body: dict[str, Json] = {key: clean(value)[:1500] if isinstance(value, str) else value for key, value in event.items()}
        reply = await self.send(Request("events", "PUBLISH", f"{self._url.rstrip('/')}/{self._to}", {"json": body}), secret, f"{payload.get('run_id')}-{seq}", SINK_S)
        if reply.effect != "applied":
            raise QueueError(f"the broker did not accept the event: {reply.body}")


def payload(args: Mapping[str, Any]) -> bytes:
    given = [name for name in ("json", "text", "base64") if name in args]
    if len(given) != 1:
        raise ValueError("give exactly one of json, text, or base64")
    value = args[given[0]]
    if given[0] == "json":
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if not isinstance(value, str):
        raise ValueError(f"{given[0]} must be a text")
    return value.encode() if given[0] == "text" else base64.b64decode(value, validate=True)


async def skip(reader: asyncio.StreamReader, size: int, cap: int) -> bytes | None:
    """Read size bytes. If they are more than cap, read them and keep nothing."""
    if size <= cap:
        return await reader.readexactly(size)
    while size:
        size -= len(await reader.readexactly(min(size, 65536)))
    return None


async def connect(login: Login, port: int, tls: ssl.SSLContext | None) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(login.host, login.port or port, ssl=tls, server_hostname=login.host if tls else None)


async def hang_up(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), 2)


async def _close(link: Link) -> None:
    with contextlib.suppress(OSError, EOFError, Refused, ValueError):
        await link.close()


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")
