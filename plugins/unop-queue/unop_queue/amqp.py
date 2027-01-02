"""RabbitMQ and each other AMQP 0-9-1 broker, with the library pika."""

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from unop.contracts import BlockedRequest, Json, Request

from .broker import CONTROL, Broker, Link, Login, Message, Refused, ThreadLink

NAME = re.compile(r"[A-Za-z0-9_.:-]{1,255}")


class Amqp(Broker):
    """The path is the queue. For PUBLISH it can also be EXCHANGE/ROUTING.KEY. PEEK puts the messages back. CONSUME takes them."""
    name = "amqp"
    schemes = {"amqp": False, "amqps": True}

    def __init__(self, *, vhost: str = "/", allow_insecure_amqp: bool = False, **table: Any) -> None:
        super().__init__(insecure=allow_insecure_amqp, **table)
        self._vhost = vhost

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        parts = topic.split("/")
        if len(parts) <= (1 if listen else 2) and all(NAME.fullmatch(part) for part in parts):
            return None
        return "not a queue" if listen else "the path must be one queue, or EXCHANGE/ROUTING.KEY"

    def canonicalize(self, raw: Request) -> Request:
        req = super().canonicalize(raw)
        if req.op != "PUBLISH" and "/" in req.target.partition("://")[2].partition("/")[2]:
            raise BlockedRequest(f"{raw.connection}: {req.op} reads one queue, not an exchange")
        return req

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        try:
            import pika
        except ImportError:
            raise Refused("RabbitMQ needs pika: install unop-plugins[queue]") from None
        tls = self.tls(login)
        settings = pika.ConnectionParameters(
            host=login.host, port=login.port or (5671 if login.secure else 5672), virtual_host=self._vhost, credentials=pika.PlainCredentials(login.user, login.password),
            ssl_options=pika.SSLOptions(tls, login.host) if tls else None, heartbeat=60, blocked_connection_timeout=timeout_s, socket_timeout=timeout_s, stack_timeout=timeout_s,
            connection_attempts=1, client_properties={"connection_name": "unop"})
        link = AmqpLink(self._max, settings)
        try:
            await link.call(link.connect)
        except BaseException:
            await link.close()
            raise
        return link


class AmqpLink(ThreadLink):
    def __init__(self, cap: int, settings: Any) -> None:
        import pika.exceptions as wrong
        super().__init__()
        self.refusals = (wrong.ChannelClosedByBroker, wrong.AuthenticationError, wrong.ProbableAuthenticationError, wrong.ProbableAccessDeniedError, wrong.UnroutableError, wrong.NackError)
        self.errors = (wrong.AMQPError,)
        self._cap, self._settings = cap, settings
        self._connection: Any = None
        self._channel: Any = None
        self._found: deque[Message] = deque()

    def connect(self) -> None:
        import pika
        self._connection = pika.BlockingConnection(self._settings)
        self._channel = self._connection.channel()

    async def publish(self, name: str, data: bytes, headers: Mapping[str, str], args: Mapping[str, Any], key: str) -> dict[str, Json]:
        import pika
        exchange, _, route = name.rpartition("/")
        about = pika.BasicProperties(content_type="application/json" if "json" in args else "text/plain" if "text" in args else "application/octet-stream",
                                     headers=dict(headers), message_id=key, delivery_mode=2)

        def work() -> None:
            self._channel.confirm_delivery()  # an error comes if no queue takes the message
            self._channel.basic_publish(exchange, route, data, about, mandatory=True)

        await self.call(work)
        return {}

    async def peek(self, name: str, limit: int, wait_s: float) -> list[Message]:
        def work() -> list[Message]:
            found: list[Message] = []
            for _ in range(limit):
                method, about, data = self._channel.basic_get(name, auto_ack=False)
                if method is None:
                    break
                found.append(self._message(name, method, about, data))
            self._channel.basic_nack(0, multiple=True, requeue=True) if found else None
            return found
        return await self.call(work)

    async def consume(self, name: str, limit: int, wait_s: float) -> list[Message]:
        found: list[Message] = []
        end = time.monotonic() + wait_s
        while len(found) < limit:
            method, about, data = await self.call(lambda: self._channel.basic_get(name, auto_ack=False))
            if method is not None:
                found.append(self._message(name, method, about, data))
            elif found or time.monotonic() >= end:
                break
            else:
                await asyncio.sleep(0.2)
        return found

    async def subscribe(self, topics: Sequence[str]) -> None:
        def take(topic: str) -> Callable[..., None]:
            return lambda _, method, about, data: self._found.append(self._message(topic, method, about, data))

        def work() -> None:
            self._channel.basic_qos(prefetch_count=1)
            for topic in topics:
                self._channel.basic_consume(topic, take(topic), auto_ack=False)

        await self.call(work)

    async def next(self) -> Message:
        while not self._found:
            await self.call(lambda: self._connection.process_data_events(time_limit=0.5))
            if not self._channel.is_open:
                raise ConnectionError("the broker closed the channel")
        return self._found.popleft()

    async def alive(self, message: Message) -> None:
        await self.call(lambda: self._connection.process_data_events(time_limit=0))

    def _message(self, queue: str, method: Any, about: Any, data: bytes) -> Message:
        async def done(good: bool) -> None:
            answer = self._channel.basic_ack if good else lambda tag: self._channel.basic_nack(tag, requeue=False)
            await self.call(lambda: answer(method.delivery_tag))
            await self.call(lambda: self._connection.process_data_events(time_limit=0))

        headers = {CONTROL.sub(" ", str(key)): CONTROL.sub(" ", str(value))[:4096] for key, value in (about.headers or {}).items()}
        return Message(queue, data if len(data) <= self._cap else None, len(data), headers, CONTROL.sub(" ", about.message_id or "")[:255], bool(method.redelivered), done)

    def shut(self) -> None:
        if self._connection is not None and self._connection.is_open:
            self._connection.close()
