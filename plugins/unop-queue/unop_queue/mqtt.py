"""MQTT 3.1.1 and 5."""

import asyncio
import contextlib
import re
import secrets
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from unop.contracts import BlockedRequest, Json, Request

from .broker import CONTROL, Broker, Link, Login, Message, Refused, connect, hang_up, nothing, skip

KEEP_S = 30
SESSION_S = 7 * 24 * 3600
QUEUE = 1000
CONNACK, PUBLISH, PUBACK, SUBACK, PINGRESP, DISCONNECT = 2, 3, 4, 9, 13, 14
REASONS = {1: "the version is not supported", 2: "the client ID is not permitted", 3: "the server is not available", 4: "the user or the password is wrong", 5: "not permitted",
           0x80: "error", 0x84: "the version is not supported", 0x85: "the client ID is not permitted", 0x86: "the user or the password is wrong", 0x87: "not permitted",
           0x88: "the server is not available", 0x8E: "a different client uses this client ID", 0x8F: "the topic filter is not valid", 0x90: "the topic is not permitted",
           0x95: "the message is too large", 0x97: "over the quota", 0x9A: "the server keeps no retained message", 0x9B: "the QoS is not supported"}
SIZES = {1: 1, 23: 1, 25: 1, 36: 1, 37: 1, 40: 1, 41: 1, 42: 1, 19: 2, 33: 2, 34: 2, 35: 2, 2: 4, 17: 4, 24: 4, 39: 4}  # properties of MQTT 5 with a fixed size
TEXTS = {3, 8, 9, 18, 21, 22, 26, 28, 31}


class Mqtt(Broker):
    """The path is the topic. PEEK reads the retained message. CONSUME gets the messages that come while it listens."""
    name = "mqtt"
    schemes = {"mqtt": False, "mqtts": True}
    extras = {"PUBLISH": ("retain",)}

    def __init__(self, *, version: Literal["5", "3.1.1"] = "5", client_id: str = "", allow_insecure_mqtt: bool = False, **table: Any) -> None:
        """client_id: a fixed name for the trigger. With it, the broker keeps the messages while the trigger is stopped."""
        super().__init__(insecure=allow_insecure_mqtt, **table)
        if version not in ("5", "3.1.1"):
            raise ValueError('version must be "5" or "3.1.1"')
        if not re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", client_id):
            raise ValueError("client_id must have only A-Z, a-z, 0-9, and _.-")
        self._five, self._client = version == "5", client_id

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        if not topic or len(topic.encode()) > 1024 or CONTROL.search(topic) or topic.startswith("$"):
            return "the path must be one topic, such as plant/pump-1/temperature"
        levels = topic.split("/")
        if not listen:
            return "a topic for one request has no + or #" if "+" in topic or "#" in topic else None
        bad = any(("+" in level and level != "+") or ("#" in level and (level != "#" or number != len(levels) - 1)) for number, level in enumerate(levels))
        return "+ must be a complete level, and # only the last one" if bad else None

    def canonicalize(self, raw: Request) -> Request:
        req = super().canonicalize(raw)
        if not isinstance(req.args.get("retain", False), bool):
            raise BlockedRequest(f"{raw.connection}: retain must be true or false")
        if req.args.get("headers") and not self._five:
            raise BlockedRequest(f"{raw.connection}: MQTT 3.1.1 has no headers")
        return req

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        reader, writer = await connect(login, 8883 if login.secure else 1883, self.tls(login))
        kept = listen and bool(self._client)
        link = MqttLink(reader, writer, self._max, self._five, self._existing)
        try:
            flags = (0 if kept else 2) | (0x80 if login.user else 0) | (0x40 if login.password else 0)
            # Session expiry, and at most 10 messages without an answer: the trigger works on one at a time.
            wanted = _properties(b"\x11" + (SESSION_S if kept else 0).to_bytes(4) + b"\x21\x00\x0a") if self._five else b""
            body = _text("MQTT") + bytes([5 if self._five else 4, flags]) + KEEP_S.to_bytes(2) + wanted + _text(self._client if kept else f"unop-{secrets.token_hex(8)}")
            await link.say(0x10, body + (_text(login.user) if login.user else b"") + (_text(login.password) if login.password else b""))
            kind, _, answer, _ = await link.packet()
            if kind != CONNACK or len(answer) < 2:
                raise ValueError("the server did not answer as MQTT does")
            _check(answer[1])
            link.start()
        except BaseException:
            writer.close()
            raise
        return link


class MqttLink(Link):
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, cap: int, five: bool, existing: bool) -> None:
        self._reader, self._writer, self._cap, self._five, self._existing = reader, writer, cap, five, existing
        self._found: asyncio.Queue[tuple[Message, bool] | Exception] = asyncio.Queue()
        self._answers: dict[int, asyncio.Future[bytes]] = {}
        self._number = 0
        self._error: Exception | None = None
        self._tasks: list[asyncio.Future[None]] = []

    def start(self) -> None:
        self._tasks = [asyncio.ensure_future(self._read()), asyncio.ensure_future(self._ping())]

    async def say(self, first: int, body: bytes) -> None:
        if self._error:
            raise self._error
        self._writer.write(bytes([first]) + _varint(len(body)) + body)
        await self._writer.drain()

    async def packet(self) -> tuple[int, int, bytes, int]:
        """The type, the flags, the body, and the size that was not kept of a PUBLISH."""
        first = (await self._reader.readexactly(1))[0]
        size = shift = 0
        while True:
            byte = (await self._reader.readexactly(1))[0]
            size |= (byte & 127) << shift
            if not byte & 128:
                break
            if (shift := shift + 7) > 21:
                raise ValueError("a packet with a wrong size")
        if first >> 4 != PUBLISH:
            if size > 65536:
                raise ValueError("a packet with a wrong size")
            return first >> 4, first & 15, await self._reader.readexactly(size), 0
        # First the head, then the content only if it is not too large.
        head = await self._reader.readexactly(2)
        head += await self._reader.readexactly(int.from_bytes(head) + (2 if first & 6 else 0))
        if self._five:
            length = b""
            while not length or length[-1] & 128:
                length += await self._reader.readexactly(1)
                if len(length) > 4:
                    raise ValueError("a packet with a wrong size")
            count = _number(length, 0)[0]
            if count > 65536:
                raise ValueError("the properties of a message are too large")
            head += length + await self._reader.readexactly(count)
        rest = size - len(head)
        if rest < 0:
            raise ValueError("a packet with a wrong size")
        data = await skip(self._reader, rest, self._cap)
        return PUBLISH, first & 15, head + (data or b""), rest if data is None else 0

    async def _read(self) -> None:
        try:
            while True:
                kind, flags, body, large = await asyncio.wait_for(self.packet(), KEEP_S * 1.5)  # the answer to a ping comes earlier
                if kind == PUBLISH:
                    if self._found.qsize() < QUEUE:  # a message with QoS 1 is not lost: the broker sends it again after the next connection
                        self._found.put_nowait(self._message(flags, body, large))
                elif kind in (PUBACK, SUBACK) and len(body) >= 2:
                    if (answer := self._answers.pop(int.from_bytes(body[:2]), None)) and not answer.done():
                        answer.set_result(body[2:])
                elif kind == DISCONNECT:
                    raise ConnectionError(f"the server closed the connection: {REASONS.get(body[0], body[0]) if body else 'no reason'}")
        except Exception as error:
            self._error = error if isinstance(error, (OSError, EOFError)) else ConnectionError(f"{type(error).__name__}: {error}")
            for answer in self._answers.values():
                if not answer.done():
                    answer.set_exception(self._error)
            self._found.put_nowait(self._error)

    async def _ping(self) -> None:
        with contextlib.suppress(OSError, EOFError):
            while True:
                await asyncio.sleep(KEEP_S / 2)
                await self.say(0xC0, b"")

    def _message(self, flags: int, body: bytes, large: int) -> tuple[Message, bool]:
        size = int.from_bytes(body[:2])
        topic, at = body[2:2 + size].decode(errors="replace"), 2 + size
        qos, number = flags >> 1 & 3, b""
        if qos:
            number, at = body[at:at + 2], at + 2
        headers: dict[str, str] = {}
        if self._five:
            headers, at = _user_properties(body, at)

        async def done(good: bool) -> None:
            await self.say(0x40, number)

        data = body[at:]
        return Message(topic, None if large else data, large or len(data), headers, "", bool(flags & 8), done if qos else nothing), bool(flags & 1)

    async def _asked(self, first: int, head: bytes, body: bytes) -> bytes:
        """Send a packet with a number and wait for its answer."""
        self._number += 1
        answer: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._answers[self._number] = answer
        await self.say(first, head + self._number.to_bytes(2) + body)
        return await answer

    async def publish(self, name: str, data: bytes, headers: Mapping[str, str], args: Mapping[str, Any], key: str) -> dict[str, Json]:
        pairs = _properties(b"".join(b"\x26" + _text(title) + _text(value) for title, value in ({"id": key} | dict(headers)).items())) if self._five else b""
        answer = await self._asked(0x32 | bool(args.get("retain")), _text(name), pairs + data)
        if self._five and answer:
            _check(answer[0])
        return {"subscribers": False} if answer[:1] == b"\x10" else {}

    async def _subscribe(self, topics: Sequence[str], qos: int, retained: bool) -> None:
        option = qos | (0 if retained or not self._five else 0x20)
        answer = await self._asked(0x82, b"", (b"\x00" if self._five else b"") + b"".join(_text(topic) + bytes([option]) for topic in topics))
        codes = answer[_number(answer, 0)[1] + _number(answer, 0)[0]:] if self._five else answer
        for code in codes:
            _check(code if code >= 0x80 else 0)

    async def peek(self, name: str, limit: int, wait_s: float) -> list[Message]:
        await self._subscribe([name], 0, True)
        with contextlib.suppress(TimeoutError):  # the broker sends it immediately. No message: nothing is retained
            async with asyncio.timeout(min(wait_s, 2)):
                while True:
                    message, retained = _got(await self._found.get())
                    if retained:
                        return [message]
        return []

    async def consume(self, name: str, limit: int, wait_s: float) -> list[Message]:
        self._existing = False
        await self.subscribe([name])
        found: list[Message] = []
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(max(wait_s, 0.2)):
                while len(found) < limit:
                    found.append(await self.next())
        return found

    async def subscribe(self, topics: Sequence[str]) -> None:
        await self._subscribe(topics, 1, self._existing)

    async def next(self) -> Message:
        while True:
            message, retained = _got(await self._found.get())
            if self._existing or not retained:
                return message
            await message.done(True)  # MQTT 3.1.1 always sends the retained message after a subscription

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        with contextlib.suppress(OSError, EOFError):
            await self.say(0xE0, b"")
        await hang_up(self._writer)


def _got(item: tuple[Message, bool] | Exception) -> tuple[Message, bool]:
    if isinstance(item, Exception):
        raise item
    return item


def _check(code: int) -> None:
    if code >= 0x80 or 0 < code < 6:
        raise Refused(f"the broker refused: {REASONS.get(code, f'code {code}')}")


def _text(value: str) -> bytes:
    data = value.encode()
    if len(data) > 65535:
        raise Refused("a text is too long for MQTT")
    return len(data).to_bytes(2) + data


def _varint(size: int) -> bytes:
    out = b""
    while True:
        size, low = divmod(size, 128)
        out += bytes([low | (128 if size else 0)])
        if not size:
            return out


def _number(data: bytes, at: int) -> tuple[int, int]:
    """A number with a variable size, and the position after it."""
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, at
        if (shift := shift + 7) > 21:
            raise ValueError("a number with a wrong size")


def _properties(data: bytes) -> bytes:
    return _varint(len(data)) + data


def _user_properties(body: bytes, at: int) -> tuple[dict[str, str], int]:
    size, at = _number(body, at)
    end, found = at + size, dict[str, str]()

    def text() -> str:
        nonlocal at
        length = int.from_bytes(body[at:at + 2])
        at += 2 + length
        return body[at - length:at].decode(errors="replace")

    while at < end:
        kind, at = body[at], at + 1
        if kind == 38:
            name, value = text(), text()
            found[CONTROL.sub(" ", name)] = CONTROL.sub(" ", value)
        elif kind == 11:
            at = _number(body, at)[1]
        elif kind in TEXTS:
            text()
        elif kind in SIZES:
            at += SIZES[kind]
        else:
            raise ValueError(f"the property {kind} is not in MQTT 5")
    return found, end
