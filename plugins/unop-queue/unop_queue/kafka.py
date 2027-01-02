"""Apache Kafka and each other server with its protocol, with the library kafka-python."""

import re
import time
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any

from unop.contracts import BlockedRequest, Json, Request

from .broker import CONTROL, Broker, Link, Login, Message, Refused, ThreadLink, nothing

NAME = re.compile(r"[A-Za-z0-9._-]{1,249}")
DAY_MS = 24 * 3600 * 1000


class Kafka(Broker):
    """The path is the topic. PEEK reads the newest records without a group. CONSUME takes the next records for the consumer group."""
    name = "kafka"
    schemes = {"kafka": False, "kafkas": True}
    extras = {"PUBLISH": ("key",)}

    def __init__(self, *, sasl: str = "SCRAM-SHA-512", allow_insecure_kafka: bool = False, **table: Any) -> None:
        """sasl: the mechanism, if there is a secret: PLAIN, SCRAM-SHA-256, or SCRAM-SHA-512."""
        super().__init__(insecure=allow_insecure_kafka, **table)
        if sasl not in ("PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"):
            raise ValueError("sasl must be PLAIN, SCRAM-SHA-256, or SCRAM-SHA-512")
        self._sasl = sasl

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        return None if NAME.fullmatch(topic) and topic not in (".", "..") else "the path must be one topic: A-Z, a-z, 0-9, and ._-"

    def canonicalize(self, raw: Request) -> Request:
        req = super().canonicalize(raw)
        if not isinstance(req.args.get("key", ""), str):
            raise BlockedRequest(f"{raw.connection}: key must be a text")
        return req

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        try:
            import kafka  # type: ignore[import-untyped]
        except ImportError:
            raise Refused("Kafka needs kafka-python: install unop-plugins[queue]") from None
        tls = self.tls(login)
        settings: dict[str, Any] = {"bootstrap_servers": f"{login.host}:{login.port or 9092}", "client_id": "unop", "bootstrap_timeout_ms": int(timeout_s * 1000),
                                    "request_timeout_ms": int(timeout_s * 1000), "security_protocol": ("SASL_" if login.password else "") + ("SSL" if tls else "PLAINTEXT"), "ssl_context": tls}
        if login.password:
            settings |= {"sasl_mechanism": self._sasl, "sasl_plain_username": login.user, "sasl_plain_password": login.password}
        return KafkaLink(kafka, settings, self._max, self._group, self._existing, timeout_s)


class KafkaLink(ThreadLink):
    def __init__(self, library: Any, settings: dict[str, Any], cap: int, group: str, existing: bool, timeout_s: float) -> None:
        super().__init__()
        wrong = library.errors
        self.refusals = tuple(getattr(wrong, name) for name in ("TopicAuthorizationFailedError", "GroupAuthorizationFailedError", "UnknownTopicOrPartitionError",
                                                                "MessageSizeTooLargeError", "SaslAuthenticationFailedError", "InvalidTopicError") if hasattr(wrong, name))
        self.errors = (wrong.KafkaError,)
        self._library, self._settings, self._cap, self._group, self._existing, self._timeout_s = library, settings, cap, group, existing, timeout_s
        self._producer: Any = None
        self._consumer: Any = None
        self._found: deque[Message] = deque()

    async def publish(self, name: str, data: bytes, headers: Mapping[str, str], args: Mapping[str, Any], key: str) -> dict[str, Json]:
        def work() -> dict[str, Json]:
            wait = int(self._timeout_s * 1000)
            self._producer = self._library.KafkaProducer(**self._settings | {"request_timeout_ms": max(1000, wait // 2)}, acks="all", max_block_ms=wait // 3, delivery_timeout_ms=wait,
                                                         max_request_size=self._cap + 65536, allow_auto_create_topics=False)
            try:
                if not self._producer.partitions_for(name):
                    raise Refused(f"the topic {name} does not exist")
            except self.errors as error:  # nothing is on its way
                raise Refused(f"{type(error).__name__}: {error}") from None
            pairs = [(title, value.encode()) for title, value in ({"id": key} | dict(headers)).items()]
            made = self._producer.send(name, value=data, key=args["key"].encode() if "key" in args else None, headers=pairs).get(timeout=self._timeout_s)
            return {"id": f"{made.partition}:{made.offset}"}
        return await self.call(work)

    def _reader(self, group: str | None, start: str) -> Any:
        self._consumer = self._library.KafkaConsumer(**self._settings, group_id=group, enable_auto_commit=False, auto_offset_reset=start, max_poll_interval_ms=DAY_MS,
                                                     fetch_max_bytes=max(self._cap * 2, 1 << 20), max_partition_fetch_bytes=max(self._cap * 2, 1 << 20), allow_auto_create_topics=False)
        return self._consumer

    async def peek(self, name: str, limit: int, wait_s: float) -> list[Message]:
        def work() -> list[Message]:
            reader = self._reader(None, "latest")
            parts = [self._library.TopicPartition(name, number) for number in sorted(reader.partitions_for_topic(name) or ())]
            if not parts:
                raise Refused(f"the topic {name} does not exist")
            first, last = reader.beginning_offsets(parts), reader.end_offsets(parts)
            parts = [part for part in parts if last[part] > first[part]]
            if not parts:
                return []
            reader.assign(parts)
            for part in parts:
                reader.seek(part, max(first[part], last[part] - limit))
            rows: list[Any] = []
            end = time.monotonic() + max(wait_s, 1)
            while time.monotonic() < end and any(reader.position(part) < last[part] for part in parts):
                rows += [row for batch in reader.poll(timeout_ms=300).values() for row in batch]
            rows.sort(key=lambda row: (row.timestamp, row.partition, row.offset))
            return [self._message(row, nothing) for row in rows[-limit:]]
        return await self.call(work)

    async def consume(self, name: str, limit: int, wait_s: float) -> list[Message]:
        await self.call(lambda: self._reader(self._group, "earliest").subscribe([name]))
        found: list[Message] = []
        end = time.monotonic() + wait_s
        while len(found) < limit and (time.monotonic() < end or not found and time.monotonic() < end + 0.5):
            found += await self._poll(limit - len(found))
        return found

    async def subscribe(self, topics: Sequence[str]) -> None:
        def work() -> None:
            reader = self._reader(self._group, "earliest" if self._existing else "latest")
            if missing := [topic for topic in topics if not reader.partitions_for_topic(topic)]:
                raise Refused(f"the topic {missing[0]} does not exist")
            reader.subscribe(list(topics))
        await self.call(work)

    async def _poll(self, limit: int) -> list[Message]:
        rows = await self.call(lambda: [row for batch in self._consumer.poll(timeout_ms=500, max_records=limit).values() for row in batch])
        return [self._message(row, self._commit(row)) for row in rows]

    async def next(self) -> Message:
        while not self._found:  # the library sends the heartbeats in its own thread, also while a run works
            self._found.extend(await self._poll(1))
        return self._found.popleft()

    def _commit(self, row: Any) -> Any:
        async def done(good: bool) -> None:
            where = self._library.TopicPartition(row.topic, row.partition)
            await self.call(lambda: self._consumer.commit({where: self._library.OffsetAndMetadata(row.offset + 1, "", -1)}))
        return done

    def _message(self, row: Any, done: Any) -> Message:
        data = row.value or b""  # a record without a value is a mark for a deletion
        headers = {CONTROL.sub(" ", str(key)): CONTROL.sub(" ", (value or b"").decode(errors="replace"))[:4096] for key, value in row.headers or []}
        if row.key:
            headers["key"] = CONTROL.sub(" ", row.key.decode(errors="replace"))[:4096]
        return Message(row.topic, data if len(data) <= self._cap else None, len(data), headers, f"{row.partition}:{row.offset}", True, done)

    def shut(self) -> None:
        if self._producer is not None:
            self._producer.close(timeout=2)
        if self._consumer is not None:
            self._consumer.close(autocommit=False)
