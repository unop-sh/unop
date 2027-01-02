"""NATS and JetStream, with the NATS client protocol."""

import asyncio
import base64
import contextlib
import json
import re
import secrets
import sys
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any

from unop.contracts import Json

from .broker import Broker, Link, Login, Message, Refused, connect, hang_up, nothing, skip

TOKEN = r"[A-Za-z0-9_-][A-Za-z0-9_$-]*"
SUBJECT = re.compile(rf"{TOKEN}(?:\.{TOKEN})*")
PATTERN = re.compile(rf"(?:{TOKEN}|\*)(?:\.(?:{TOKEN}|\*))*(?:\.>)?")
QUEUE = 1000
API_S = 10.0
PULL_S = 30.0
ACK_S = 60


class Nats(Broker):
    """The path is the subject. Without jetstream, NATS keeps no message: CONSUME and the trigger get only what comes while they listen."""
    name = "nats"
    schemes = {"nats": False, "tls": True}
    reserved = {"nats-msg-id"}

    def __init__(self, *, jetstream: bool = False, allow_insecure_nats: bool = False, **table: Any) -> None:
        """jetstream: PUBLISH waits until a stream has the message, and the trigger loses no message."""
        super().__init__(insecure=allow_insecure_nats, **table)
        self._jetstream = jetstream

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        if len(topic) <= 255 and (PATTERN if listen else SUBJECT).fullmatch(topic):
            return "a subject of the server itself is not permitted" if topic.startswith("_INBOX") else None
        return "the path must be one subject, such as orders.new, without * or >" if not listen else "not a subject, such as orders.*"

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        reader, writer = await connect(login, 4222, None)
        try:
            line = await reader.readuntil(b"\r\n")
            if not line.startswith(b"INFO "):
                raise ValueError("the server did not answer as NATS does")
            info = json.loads(line[5:])
            if tls := self.tls(login):
                await writer.start_tls(tls, server_hostname=login.host)
            elif info.get("tls_required"):
                raise Refused("the server needs TLS: use tls:// in the address")
            who = {} if not login.password else {"user": login.user, "pass": login.password} if login.user else {"auth_token": login.password}
            hello = {"verbose": False, "pedantic": False, "tls_required": bool(tls), "name": "unop", "lang": "python", "version": "1", "headers": True, "no_responders": True, "protocol": 1}
            link = NatsLink(reader, writer, self._max, self._group, self._jetstream, self._existing, int(info.get("max_payload", 0)))
            await link.say(f"CONNECT {json.dumps(hello | who)}\r\n".encode())
            await link.flush()
        except BaseException:
            writer.close()
            raise
        return link


class NatsLink(Link):
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, cap: int, group: str, jetstream: bool, existing: bool, largest: int) -> None:
        self._reader, self._writer, self._cap, self._group, self._jetstream, self._existing, self._largest = reader, writer, cap, group, jetstream, existing, largest
        self._pongs: deque[asyncio.Future[None]] = deque()
        self._queues: dict[str, asyncio.Queue[Message | Exception]] = {}
        self._pull: tuple[str, str, asyncio.Queue[Message | Exception], str] | None = None
        self._listening: asyncio.Queue[Message | Exception] = asyncio.Queue()
        self._lost = False
        self._broken: Exception | None = None
        self._pump = asyncio.ensure_future(self._read())

    async def say(self, data: bytes) -> None:
        if self._broken:
            raise self._broken
        self._writer.write(data)
        await self._writer.drain()

    async def flush(self) -> None:
        """After the answer to a PING, the server processed all that came before it."""
        pong = asyncio.get_running_loop().create_future()
        self._pongs.append(pong)
        await self.say(b"PING\r\n")
        await pong

    async def _read(self) -> None:
        try:
            while True:
                line = (await self._reader.readuntil(b"\r\n"))[:-2]
                word, _, rest = line.partition(b" ")
                match word.upper():
                    case b"PING":
                        self._writer.write(b"PONG\r\n")
                    case b"PONG":
                        if self._pongs:
                            _set(self._pongs.popleft(), None)
                    case b"-ERR":
                        error = Refused(rest.decode(errors="replace").strip(" '"))
                        if self._pongs:
                            _set(self._pongs[0], error)  # its PONG still comes, except after an error that ends the connection
                        else:
                            print(f"nats: {error}", file=sys.stderr, flush=True)
                    case b"MSG" | b"HMSG":
                        await self._take(word.upper() == b"HMSG", rest.decode().split())
        except Exception as error:
            self._broken = error if isinstance(error, (OSError, EOFError)) else ConnectionError(f"{type(error).__name__}: {error}")
            for pong in self._pongs:
                _set(pong, self._broken)
            for queue in self._queues.values():
                queue.put_nowait(self._broken)

    async def _take(self, headed: bool, words: list[str]) -> None:
        total = int(words[-1])
        head = int(words[-2]) if headed else 0
        body = words[2:-2] if headed else words[2:-1]
        if not 0 <= head <= min(total, 65536):
            raise ValueError("a message with wrong sizes")
        headers = _headers(await self._reader.readexactly(head)) if head else {}
        data = await skip(self._reader, total - head, self._cap)
        await self._reader.readexactly(2)
        message = self._message(words[0], data, total - head, headers, body[0] if body else "")
        if (queue := self._queues.get(words[1])) is not None:
            if queue.qsize() < QUEUE:
                queue.put_nowait(message)
            elif not self._lost:
                self._lost = True
                print(f"nats: more than {QUEUE} messages wait. The next ones are lost. To keep them, use jetstream = true", file=sys.stderr, flush=True)

    def _message(self, subject: str, data: bytes | None, size: int, headers: dict[str, str], reply: str) -> Message:
        words = reply.split(".")
        if words[:2] != ["$JS", "ACK"] or len(words) < 9:
            return Message(subject, data, size, headers, "", False, nothing)
        first = 2 if len(words) == 9 else 4  # a long form also has the domain and the account

        async def done(good: bool) -> None:
            await self.say(_pub(reply, b"+ACK" if good else b"+TERM"))
            await self.flush()

        return Message(subject, data, size, headers | {":reply": reply}, f"{words[first]}:{words[first + 3]}", words[first + 2] != "1", done)

    async def _subscribe(self, subject: str, group: str = "", queue: asyncio.Queue[Message | Exception] | None = None) -> asyncio.Queue[Message | Exception]:
        sid = str(len(self._queues) + 1)
        self._queues[sid] = queue if queue is not None else asyncio.Queue()
        await self.say(f"SUB {subject} {group + ' ' if group else ''}{sid}\r\n".encode())
        await self.flush()
        return self._queues[sid]

    async def _ask(self, subject: str, data: bytes, headers: Mapping[str, str] | None = None) -> Message:
        inbox = f"_INBOX.{secrets.token_hex(12)}"
        queue = await self._subscribe(inbox)
        sid = next(sid for sid, found in self._queues.items() if found is queue)
        try:
            await self.say(_pub(subject, data, headers, inbox))
            reply = _got(await asyncio.wait_for(queue.get(), API_S))
        finally:
            self._queues[sid] = asyncio.Queue()  # keep the number: the next subscription must get a new one
            with contextlib.suppress(OSError, EOFError):
                await self.say(f"UNSUB {sid}\r\n".encode())
        if reply.headers.get(":status") == "503":
            raise Refused("no stream takes this subject, or JetStream is off")
        return reply

    async def _api(self, path: str, body: Mapping[str, Any]) -> Any:
        reply = await self._ask(f"$JS.API.{path}", json.dumps(body).encode())
        if reply.data is None:
            raise Refused("the answer is more than max_bytes")
        found = json.loads(reply.data)
        if error := found.get("error"):
            raise Refused(f"JetStream: {error.get('description')} ({error.get('code')})")
        return found

    async def _stream(self, subject: str) -> str:
        names: Any = (await self._api("STREAM.NAMES", {"subject": subject})).get("streams")
        if not names:
            raise Refused(f"no stream keeps {subject}")
        return str(names[0])

    async def publish(self, name: str, data: bytes, headers: Mapping[str, str], args: Mapping[str, Any], key: str) -> dict[str, Json]:
        if self._largest and len(data) > self._largest:
            raise Refused(f"the server takes at most {self._largest} bytes")
        headers = dict(headers) | {"Nats-Msg-Id": key}  # a stream drops a second message with this ID
        if not self._jetstream:
            await self.say(_pub(name, data, headers))
            await self.flush()
            return {}
        reply = await self._ask(name, data, headers)
        found = json.loads(reply.data or b"{}")
        if error := found.get("error"):
            raise Refused(f"JetStream: {error.get('description')} ({error.get('code')})")
        return {"id": f"{found['stream']}:{found['seq']}", "duplicate": bool(found.get("duplicate"))}

    async def peek(self, name: str, limit: int, wait_s: float) -> list[Message]:
        stream = await self._stream(name)
        reply = await self._ask(f"$JS.API.STREAM.MSG.GET.{stream}", json.dumps({"last_by_subj": name}).encode())
        if reply.data is None:
            return [Message(name, None, reply.size, {}, "", False, nothing)]
        found = json.loads(reply.data)
        if error := found.get("error"):
            if error.get("code") == 404:
                return []
            raise Refused(f"JetStream: {error.get('description')} ({error.get('code')})")
        row = found["message"]
        data = base64.b64decode(row.get("data") or "")
        return [Message(row["subject"], data if len(data) <= self._cap else None, len(data), _headers(base64.b64decode(row.get("hdrs") or "")), f"{stream}:{row['seq']}", False, nothing)]

    async def consume(self, name: str, limit: int, wait_s: float) -> list[Message]:
        await self.subscribe([name])
        found: list[Message] = []
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(max(wait_s, 0.2)):
                while len(found) < limit:
                    found.append(await self.next())
        return found

    async def subscribe(self, topics: Sequence[str]) -> None:
        if not self._jetstream:
            for topic in topics:
                await self._subscribe(topic, self._group, self._listening)
            return
        streams = {await self._stream(topic) for topic in topics}
        if len(streams) != 1:
            raise Refused("the topics are in more than one stream. Start one trigger for each stream")
        stream = streams.pop()
        wanted: dict[str, Any] = {"filter_subject": topics[0]} if len(topics) == 1 else {"filter_subjects": list(topics)}  # a list needs NATS 2.10
        await self._api(f"CONSUMER.DURABLE.CREATE.{stream}.{self._group}", {"stream_name": stream, "config": {
            "durable_name": self._group, "ack_policy": "explicit", "deliver_policy": "all" if self._existing else "new", "ack_wait": ACK_S * 10**9, "max_ack_pending": 100, **wanted}})
        inbox = f"_INBOX.{secrets.token_hex(12)}"
        self._pull = (stream, self._group, await self._subscribe(inbox), inbox)

    async def next(self) -> Message:
        if self._pull is None:
            return _got(await self._listening.get())
        stream, consumer, queue, inbox = self._pull
        while True:
            await self.say(_pub(f"$JS.API.CONSUMER.MSG.NEXT.{stream}.{consumer}", json.dumps({"batch": 1, "expires": int(PULL_S * 1e9)}).encode(), None, inbox))
            message = _got(await asyncio.wait_for(queue.get(), PULL_S + API_S))
            if ":status" not in message.headers:
                return message
            if message.headers[":status"] not in ("404", "408", "409"):
                raise ConnectionError(f"JetStream sent status {message.headers[':status']}")

    async def alive(self, message: Message) -> None:
        if reply := message.headers.get(":reply"):
            await self.say(_pub(reply, b"+WPI"))

    async def close(self) -> None:
        self._pump.cancel()
        await hang_up(self._writer)


def _set(future: asyncio.Future[None], error: Exception | None) -> None:
    if not future.done():
        future.set_result(None) if error is None else future.set_exception(error)


def _got(item: Message | Exception) -> Message:
    if isinstance(item, Exception):
        raise item
    return item


def _pub(subject: str, data: bytes, headers: Mapping[str, str] | None = None, reply: str = "") -> bytes:
    to = f"{subject} {reply}".strip()
    if not headers:
        return f"PUB {to} {len(data)}\r\n".encode() + data + b"\r\n"
    head = b"NATS/1.0\r\n" + b"".join(f"{key}: {value}\r\n".encode() for key, value in headers.items()) + b"\r\n"
    return f"HPUB {to} {len(head)} {len(head) + len(data)}\r\n".encode() + head + data + b"\r\n"


def _headers(raw: bytes) -> dict[str, str]:
    """The status of an answer of JetStream is in the first line."""
    first, _, rest = raw.decode(errors="replace").partition("\r\n")
    found = {key.strip(): value.strip() for line in rest.split("\r\n") if ":" in line for key, _, value in [line.partition(":")] if key.strip()}
    status = first.removeprefix("NATS/1.0").strip().partition(" ")[0]
    return {key: value for key, value in found.items() if not key.startswith(":")} | ({":status": status} if status else {})
