"""Redis Streams, with the RESP protocol."""

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from unop.contracts import Json

from .broker import Broker, Link, Login, Message, Refused, connect, hang_up, skip

NAME = re.compile(r"[A-Za-z0-9_.:{}/-]{1,255}")
BLOCK_S = 5
MAX_ITEMS = 100_000


class TooBig:
    """A value that the reader did not keep."""

    def __init__(self, size: int) -> None:
        self.size = size


class Redis(Broker):
    """The path is the stream. PEEK reads the newest entries and changes nothing. CONSUME takes the next entries for the consumer group."""
    name = "redis"
    schemes = {"redis": False, "rediss": True}
    reserved = {"id", "data"}

    def __init__(self, *, consumer: str = "unop", allow_insecure_redis: bool = False, **table: Any) -> None:
        """consumer: a name for this computer. Two programs with one group need two names."""
        super().__init__(insecure=allow_insecure_redis, **table)
        if not NAME.fullmatch(consumer):
            raise ValueError("consumer has a character that is not permitted")
        self._consumer = consumer

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        return None if NAME.fullmatch(topic) else "the path must be one stream: A-Z, a-z, 0-9, and _.:{}/-"

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        link = RedisLink(*await connect(login, 6379, self.tls(login)), self._max, self._group, self._consumer, self._existing)
        try:
            if login.password:
                await link.call("AUTH", *([login.user] if login.user else []), login.password)
        except BaseException:
            await link.close()
            raise
        return link


class RedisLink(Link):
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, cap: int, group: str, consumer: str, existing: bool) -> None:
        self._reader, self._writer, self._cap, self._group, self._consumer, self._existing = reader, writer, cap, group, consumer, existing
        self._topics: list[str] = []
        self._old = True

    async def call(self, *parts: str | bytes | int) -> Any:
        items = [part if isinstance(part, bytes) else str(part).encode() for part in parts]
        self._writer.write(b"*%d\r\n" % len(items) + b"".join(b"$%d\r\n%s\r\n" % (len(item), item) for item in items))
        await self._writer.drain()
        reply = await self._reply()
        if isinstance(reply, Refused):
            raise reply
        return reply

    async def _reply(self, depth: int = 0) -> Any:
        line = (await self._reader.readuntil(b"\r\n"))[:-2]
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return rest.decode(errors="replace")
        if kind == b"-":
            return Refused(rest.decode(errors="replace"))
        if kind == b":":
            return int(rest)
        size = int(rest)
        if size < 0:
            return None
        if kind == b"$":
            data = await skip(self._reader, size, self._cap)
            await self._reader.readexactly(2)
            return TooBig(size) if data is None else data
        if kind == b"*" and depth < 8 and size <= MAX_ITEMS:
            return [await self._reply(depth + 1) for _ in range(size)]
        raise ValueError("the server did not answer as Redis does")

    async def publish(self, name: str, data: bytes, headers: Mapping[str, str], args: Mapping[str, Any], key: str) -> dict[str, Json]:
        fields = [part for pair in headers.items() for part in pair]
        entry = await self.call("XADD", name, "*", *fields, "id", key, "data", data)
        return {"id": entry.decode()}

    async def peek(self, name: str, limit: int, wait_s: float) -> list[Message]:
        return [self._message(name, entry, False) for entry in reversed(await self.call("XREVRANGE", name, "+", "-", "COUNT", limit))]

    async def consume(self, name: str, limit: int, wait_s: float) -> list[Message]:
        await self._make_group(name, "0")
        found = await self._read([name], limit, "0", 0)
        return found or await self._read([name], limit, ">", wait_s)

    async def subscribe(self, topics: Sequence[str]) -> None:
        self._topics = list(topics)
        for topic in topics:
            await self._make_group(topic, "0" if self._existing else "$", "MKSTREAM")

    async def next(self) -> Message:
        while True:  # first the entries that an earlier process of this consumer did not complete
            found = await self._read(self._topics, 1, "0" if self._old else ">", 0 if self._old else BLOCK_S)
            if found:
                return found[0]
            self._old = False

    async def _make_group(self, name: str, start: str, *more: str) -> None:
        try:
            await self.call("XGROUP", "CREATE", name, self._group, start, *more)
        except Refused as error:
            if not str(error).startswith("BUSYGROUP"):
                raise

    async def _read(self, names: Sequence[str], limit: int, start: str, wait_s: float) -> list[Message]:
        block = ("BLOCK", max(1, int(wait_s * 1000))) if wait_s else ()
        streams = await self.call("XREADGROUP", "GROUP", self._group, self._consumer, "COUNT", limit, *block, "STREAMS", *names, *[start] * len(names))
        return [self._message(name.decode(), entry, start != ">") for name, entries in streams or [] for entry in entries]

    def _message(self, name: str, entry: Any, again: bool) -> Message:
        entry_id = entry[0].decode()
        flat = entry[1] or []  # empty: XDEL or MAXLEN removed the entry before the group read it
        large = next((part.size for part in flat if isinstance(part, TooBig)), 0)
        size = large or sum(len(part) for part in flat[1::2])
        found = {} if large else {key.decode(errors="replace"): value for key, value in zip(flat[::2], flat[1::2], strict=True)}
        data = found.pop("data", None)
        headers = {key: value.decode(errors="replace") for key, value in found.items()}
        if data is None:  # the stream of a different program: its fields are the message
            data, headers = json.dumps(headers, ensure_ascii=False).encode(), {}
        keep = data if not large and size <= self._cap else None

        async def done(good: bool) -> None:
            await self.call("XACK", name, self._group, entry_id)

        return Message(name, keep, size, headers if keep is not None else {}, entry_id, again, done)

    async def close(self) -> None:
        await hang_up(self._writer)
