import asyncio
import base64
import json
import ssl
import subprocess
import sys
import types
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

import pytest
import unop_queue
from unop.contracts import BlockedRequest, Request
from unop_queue import Amqp, Kafka, Mqtt, Nats, Redis
from unop_queue.broker import Broker, Link, Login, Message, QueueError, Refused, payload

SAMPLES: dict[type[Broker], tuple[str, list[str], list[str]]] = {
    Redis: ("redis", ["orders", "app:{1}/orders-2"], ["", "a b", "a\nb", "a*", "ä"]),
    Nats: ("nats", ["orders", "orders.new.eu-1"], ["", "orders.*", "orders.>", ">", "a..b", ".a", "a b", "$JS.API.STREAM.DELETE.x", "$SYS.a", "_INBOX.a"]),
    Mqtt: ("mqtt", ["plant/pump-1/temperature", "a b/ä"], ["", "plant/+/t", "plant/#", "#", "$SYS/broker/uptime", "$share/g/t"]),
    Amqp: ("amqp", ["orders", "events/orders.new"], ["", "a/b/c", "/a", "a/", "a b", "a*", "a#"]),
    Kafka: ("kafka", ["orders", "orders.new_1"], ["", "a/b", "a b", "a*"])}


def request(name: str, op: str = "PUBLISH", topic: str = "orders", base: str = "", **args: Any) -> Request:
    return Request("q", op, f"{base or f'{name}://localhost'}/{topic}", args)


@pytest.mark.parametrize("broker", SAMPLES)
def test_only_one_plain_topic_is_a_path(broker: type[Any]) -> None:
    name, good, bad = SAMPLES[broker]
    for topic in good:
        req = broker().canonicalize(request(name, topic=topic, text="x"))
        assert req.target == f"{name}://localhost/{topic}" and broker().classify(req) == "mutate"
    for topic in bad:
        with pytest.raises(BlockedRequest):
            broker().canonicalize(request(name, topic=topic, text="x"))
        with pytest.raises(ValueError, match="to:|to") if topic else pytest.raises(BlockedRequest):
            broker(to=topic) if topic else broker().canonicalize(request(name, topic="", text="x"))


@pytest.mark.parametrize("broker", SAMPLES)
def test_wrong_arguments_never_reach_the_broker(broker: type[Any]) -> None:
    name = SAMPLES[broker][0]
    mine = broker(max_bytes=10)
    wrong: list[dict[str, Any]] = [{}, {"text": "a", "json": 1}, {"text": 1}, {"base64": "%"}, {"text": "x" * 11}, {"json": "x" * 9}, {"json": float("nan")}, {"text": "a", "headers": {"a": 1}},
                                   {"text": "a", "headers": {"a\r\nb": "x"}}, {"text": "a", "headers": {"a": "x\r\ny"}}, {"text": "a", "headers": "a"}, {"text": "a", "ttl": 1}]
    for args in wrong:
        with pytest.raises(BlockedRequest):
            mine.canonicalize(request(name, **args))
    for args in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"wait_s": -1}, {"wait_s": 60}, {"wait_s": "1"}, {"text": "a"}):
        for op in ("PEEK", "CONSUME"):
            with pytest.raises(BlockedRequest):
                mine.canonicalize(request(name, op, **args))
    for op in ("DELETE", "PURGE", "SUBSCRIBE"):
        with pytest.raises(BlockedRequest):
            mine.canonicalize(request(name, op))
    for base in ("http://localhost", f"{name}://user:password@localhost", f"{name}://localhost?x=1"):
        with pytest.raises(BlockedRequest):
            mine.canonicalize(request(name, base=base, text="a"))
    for op in ("PEEK", "consume"):
        assert mine.classify(mine.canonicalize(request(name, op, limit=2))) == "read"


@pytest.mark.parametrize("broker", SAMPLES)
def test_the_table_is_checked_before_a_connection(broker: type[Any]) -> None:
    name = SAMPLES[broker][0]
    for table in ({"url": "http://a"}, {"topics": "a"}, {"topics": ["a\nb"]}, {"secret_ref": "abc"}, {"group": "a b"}, {"max_bytes": 0}, {"max_bytes": 10**9}, {"events": "run.FAILED"}):
        with pytest.raises(ValueError):
            broker(**table)
    with pytest.raises(ValueError, match="set url and topics"):
        asyncio.run(broker().listen(None))
    with pytest.raises(QueueError, match="set url and to"):
        asyncio.run(broker().emit(1, "run.FAILED", {}))
    mine = broker()
    reply = asyncio.run(mine.send(mine.canonicalize(request(name, base=f"{name}://broker.example.com", text="a")), "ann:s3cret-word", "k", 5))
    assert reply.effect == "none" and "TLS" in str(reply.body) and "s3cret-word" not in str(reply.body)


def test_options_of_one_broker() -> None:
    with pytest.raises(ValueError, match="version"):
        Mqtt(version="4")  # type: ignore[arg-type]
    with pytest.raises(BlockedRequest, match="no headers"):
        Mqtt(version="3.1.1").canonicalize(request("mqtt", text="a", headers={"a": "b"}))
    with pytest.raises(BlockedRequest, match="retain"):
        Mqtt().canonicalize(request("mqtt", text="a", retain="yes"))
    with pytest.raises(BlockedRequest, match="belongs to unop"):
        Redis().canonicalize(request("redis", text="a", headers={"Data": "b"}))
    with pytest.raises(BlockedRequest, match="belongs to unop"):
        Nats().canonicalize(request("nats", text="a", headers={"Nats-Msg-Id": "b"}))
    with pytest.raises(BlockedRequest, match="not an exchange"):
        Amqp().canonicalize(request("amqp", "CONSUME", "events/a"))
    with pytest.raises(BlockedRequest, match="key"):
        Kafka().canonicalize(request("kafka", text="a", key=1))
    with pytest.raises(ValueError, match="sasl"):
        Kafka(sasl="GSSAPI")
    for good in (["plant/+/temperature"], ["plant/#"], ["#"]):
        Mqtt(topics=good)
    for bad in (["plant/a+"], ["#/a"], ["$SYS/#"]):
        with pytest.raises(ValueError):
            Mqtt(topics=bad)
    Nats(topics=["orders.*", "orders.>"])
    with pytest.raises(ValueError):
        Nats(topics=["$JS.>"])


def test_the_content_of_a_message() -> None:
    async def done(good: bool) -> None: ...

    def event(data: bytes | None) -> Any:
        return Message("a", data, 9, {"x": "1", ":reply": "inner"}, "1", False, done).event("redis")
    assert event(b'{"a": 1}')["json"] == {"a": 1} and event(b"[1]")["json"] == [1]
    assert event(b"81.5")["text"] == "81.5" and event(b'{"a": NaN}')["text"] == '{"a": NaN}' and event(b"[" * 100_000)["text"][0] == "["
    assert event(b"\xff")["base64"] == "/w==" and event(None)["too_big"] is True and event(b"")["headers"] == {"x": "1"}
    assert payload({"json": {"ä": 1}}) == '{"ä":1}'.encode() and payload({"base64": base64.b64encode(b"\0").decode()}) == b"\0"


# The trigger loop, with a broker in memory

class Memory(Broker):
    name, schemes = "memory", {"memory": True}

    def __init__(self, links: list[Any], **table: Any) -> None:
        super().__init__(url="memory://a", topics=["t"], **table)
        self.links, self.answers = links, list[Any]()

    def wrong(self, topic: str, *, listen: bool) -> str | None:
        return None

    async def open(self, login: Login, timeout_s: float, *, listen: bool = False) -> Link:
        rows = self.links.pop(0) if self.links else [asyncio.CancelledError()]
        if isinstance(rows, Exception):
            raise rows
        return MemoryLink(self, rows)


class MemoryLink(Link):
    def __init__(self, broker: Memory, rows: list[Any]) -> None:
        self.broker, self.rows = broker, rows

    async def subscribe(self, topics: Sequence[str]) -> None: ...

    async def next(self) -> Message:
        row = self.rows.pop(0)
        if isinstance(row, BaseException):
            raise row
        key, again, fails = row

        async def done(good: bool) -> None:
            if fails:
                raise ConnectionError("broken")
            self.broker.answers.append((key, good))
        return Message("t", None if key == "big" else key.encode(), 99, {}, key, again, done)


def listen(broker: Broker, states: Mapping[str, str] | None = None) -> list[Any]:
    got: list[Any] = []

    async def dispatch(event: Any) -> Any:
        got.append(event["id"])
        return {"state": (states or {}).get(event["id"], "SUCCEEDED")}

    async def main() -> None:
        try:
            await broker.listen(dispatch)
        except asyncio.CancelledError:
            pass
    asyncio.run(main())
    return got


def test_the_trigger_answers_after_the_run_and_connects_again(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("unop_queue.broker.RETRY_S", (0.01, 0.02))
    # The link breaks after the run of b, thus the broker sends b again. It must not run two times.
    broker = Memory([[("a", False, False), ("b", False, True)], ConnectionError("still down"), [("b", True, False), ("big", False, False), ("c", False, False), asyncio.CancelledError()]])
    assert listen(broker, {"c": "FAILED"}) == ["a", "b", "c"]
    assert broker.answers == [("a", True), ("b", True), ("big", False), ("c", True)]
    err = capsys.readouterr().err
    assert "broken. The next try is in 0.01 s" in err and "still down" in err and "refused a message of 99 bytes" in err


def test_a_workflow_that_does_not_start_leaves_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = Memory([[("a", False, False)]])
    with pytest.raises(QueueError, match="still at the broker"):
        listen(broker, {"a": "REFUSED"})
    assert broker.answers == []


def test_a_wrong_first_connection_stops_the_trigger() -> None:
    with pytest.raises(QueueError, match="wrong password"):
        listen(Memory([Refused("wrong password")]))


# The codecs, with servers that send exact bytes

def send(scripted: Any, broker: Any, server: Any, op: str = "PUBLISH", topic: str = "orders", secret: str | None = None, timeout_s: float = 3, **args: Any) -> Any:
    async def client(port: int) -> Any:
        return await broker.send(broker.canonicalize(request(broker.name, op, topic, f"{broker.name}://127.0.0.1:{port}", **args)), secret, "key-1", timeout_s)
    return scripted(server, client)


def test_redis_sends_exact_bytes(scripted: Any) -> None:
    seen = b""

    async def server(reader: Any, writer: Any) -> None:
        nonlocal seen
        seen += await reader.readuntil(b"pw\r\n")
        writer.write(b"+OK\r\n")
        seen += await reader.readuntil(b"hello\r\n")
        writer.write(b"$3\r\n1-0\r\n")
        await writer.drain()
    reply = send(scripted, Redis(), server, secret="ann:pw", text="hello", headers={"h": "v"})
    assert (reply.effect, reply.body) == ("applied", {"topic": "orders", "size": 5, "id": "1-0"})
    assert seen == b"*3\r\n$4\r\nAUTH\r\n$3\r\nann\r\n$2\r\npw\r\n*9\r\n$4\r\nXADD\r\n$6\r\norders\r\n$1\r\n*\r\n$1\r\nh\r\n$1\r\nv\r\n$2\r\nid\r\n$5\r\nkey-1\r\n$4\r\ndata\r\n$5\r\nhello\r\n"


@pytest.mark.parametrize(("answer", "effect", "text"), [
    (b"-NOPERM no permission for ann\r\n", "none", "NOPERM"), (b"", "unknown", "the broker closed the connection"), (b"HTTP/1.1 400 Bad\r\n", "unknown", ""), (b"*999999999\r\n", "unknown", "did not answer"),
    (b"$x\r\n", "unknown", "")])
def test_redis_with_a_wrong_or_a_missing_answer(scripted: Any, answer: bytes, effect: str, text: str) -> None:
    async def server(reader: Any, writer: Any) -> None:
        await reader.readuntil(b"hello\r\n")
        writer.write(answer)
        await writer.drain()
    reply = send(scripted, Redis(), server, text="hello")
    assert reply.effect == effect and text in str(reply.body), reply


def test_redis_reads_other_streams_and_keeps_no_large_entry(scripted: Any) -> None:
    def bulk(value: bytes) -> bytes:
        return b"$%d\r\n%s\r\n" % (len(value), value)

    async def server(reader: Any, writer: Any) -> None:
        await reader.readuntil(b"COUNT\r\n$1\r\n2\r\n")
        writer.write(b"*2\r\n*2\r\n" + bulk(b"2-0") + b"*2\r\n" + bulk(b"data") + bulk(b"x" * 300_000) + b"*2\r\n" + bulk(b"1-0") + b"*4\r\n" + bulk(b"user") + bulk(b"7") + bulk(b"act") + bulk(b"login"))
        await writer.drain()
    reply = send(scripted, Redis(), server, "PEEK", limit=2)
    first, second = reply.body["messages"]
    assert first["json"] == {"user": "7", "act": "login"} and second["too_big"] is True and second["size"] == 300_000


NATS_INFO = b'INFO {"max_payload":100,"headers":true}\r\n'


def test_nats_answers_a_ping_and_reports_a_denied_subject(scripted: Any) -> None:
    seen: list[bytes] = []

    async def server(reader: Any, writer: Any) -> None:
        writer.write(NATS_INFO)
        seen.append(await reader.readuntil(b"PING\r\n"))
        writer.write(b"PING\r\nPONG\r\n")
        seen.append(await reader.readuntil(b"PONG\r\n"))
        seen.append(await reader.readuntil(b"PING\r\n"))
        writer.write(b"-ERR 'Permissions Violation for Publish to \"orders\"'\r\nPONG\r\n")
        await writer.drain()
        await reader.read()
    reply = send(scripted, Nats(), server, text="hello", secret="token-1")
    assert reply.effect == "none" and "Permissions Violation" in reply.body and "token-1" not in reply.body
    assert json.loads(seen[0].split(b"\r\n")[0].removeprefix(b"CONNECT "))["auth_token"] == "token-1"
    assert seen[2] == b"HPUB orders 32 37\r\nNATS/1.0\r\nNats-Msg-Id: key-1\r\n\r\nhello\r\nPING\r\n"


@pytest.mark.parametrize(("info", "text"), [(b'INFO {"tls_required":true}\r\n', "use tls://"), (b"HTTP/1.1 400\r\n", "as NATS does"), (b"INFO {\r\n", "")])
def test_nats_with_a_wrong_server(scripted: Any, info: bytes, text: str) -> None:
    async def server(reader: Any, writer: Any) -> None:
        writer.write(info)
        await writer.drain()
        await reader.read()
    reply = send(scripted, Nats(), server, text="hello")
    assert reply.effect == "none" and text in reply.body


def test_nats_refuses_what_the_server_cannot_take_and_wrong_sizes(scripted: Any) -> None:
    async def server(reader: Any, writer: Any) -> None:
        writer.write(NATS_INFO)
        await reader.readuntil(b"PING\r\n")
        writer.write(b"PONG\r\n")
        await reader.readuntil(b"PING\r\n")
        writer.write(b"PONG\r\nHMSG orders 1 900 10\r\n")
        await writer.drain()
        await reader.read()
    assert "at most 100 bytes" in send(scripted, Nats(), server, text="x" * 101).body
    reply = send(scripted, Nats(), server, "CONSUME", wait_s=1)
    assert reply.effect == "none" and "wrong sizes" in reply.body


def test_mqtt_sends_exact_bytes_and_reads_a_reason(scripted: Any) -> None:
    seen: list[bytes] = []

    async def server(reader: Any, writer: Any) -> None:
        seen.append(await reader.readexactly(2))
        seen.append(await reader.readexactly(seen[0][1]))
        writer.write(b"\x20\x03\x00\x00\x00")
        seen.append(await reader.readuntil(b"81.5"))
        writer.write(b"\x40\x04\x00\x01\x87\x00")
        await writer.drain()
        await reader.read()
    reply = send(scripted, Mqtt(), server, topic="a/b", text="81.5", retain=True, secret="ann:pw")
    assert reply.effect == "none" and "not permitted" in reply.body
    assert seen[1].startswith(b"\x00\x04MQTT\x05\xc2\x00\x1e\x08\x11\x00\x00\x00\x00\x21\x00\x0a") and seen[1].endswith(b"\x00\x03ann\x00\x02pw")
    properties = b"\x26\x00\x02id\x00\x05key-1"
    assert seen[2] == b"\x33\x18" + b"\x00\x03a/b" + b"\x00\x01" + bytes([len(properties)]) + properties + b"81.5"


@pytest.mark.parametrize(("answer", "text"), [
    (b"\x20\x03\x00\x86\x00", "password is wrong"), (b"\x20\x02\x00\x05", "not permitted"), (b"HTTP/1.1 400 Bad Request\r\n", ""), (b"\x20\xff\xff\xff\xff\x01", "wrong size"), (b"\x20\xff\xff\x7f", "wrong size"), (b"", "")])
def test_mqtt_with_a_wrong_server(scripted: Any, answer: bytes, text: str) -> None:
    async def server(reader: Any, writer: Any) -> None:
        await reader.readuntil(b"MQTT")
        writer.write(answer)
        await writer.drain()
    reply = send(scripted, Mqtt(), server, topic="a", text="x")
    assert reply.effect == "none" and text in str(reply.body), reply


def test_mqtt_messages_with_properties_large_content_and_wrong_properties(scripted: Any) -> None:
    from unop_queue.mqtt import _varint

    def message(properties: bytes, data: bytes) -> bytes:
        body = b"\x00\x01a" + _varint(len(properties)) + properties + data
        return b"\x30" + _varint(len(body)) + body

    def server(*packets: bytes) -> Any:
        async def serve(reader: Any, writer: Any) -> None:
            await reader.readuntil(b"unop-")
            await reader.readexactly(16)
            writer.write(b"\x20\x03\x00\x00\x00")
            await reader.readexactly(1 + 1 + 2 + 1 + 3 + 1)
            writer.write(b"\x90\x04\x00\x01\x00\x01" + b"".join(packets))
            await writer.drain()
            await reader.read()
        return serve
    many = b"\x01\x01\x02\x00\x00\x00\x09\x03\x00\x04text\x0b\x81\x01\x23\x00\x01\x26\x00\x01k\x00\x02v\n"
    reply = send(scripted, Mqtt(max_bytes=1000), server(message(many, b"81.5"), message(b"", b"x" * 5000)), "CONSUME", "a", limit=2, wait_s=2)
    first, second = reply.body["messages"]
    assert (first["text"], first["headers"]) == ("81.5", {"k": "v "}) and (second["size"], second["too_big"]) == (5000, True)
    reply = send(scripted, Mqtt(), server(message(b"\x7e", b"x")), "CONSUME", "a", wait_s=2)
    assert reply.effect == "none" and "not in MQTT 5" in reply.body


@pytest.fixture(scope="module")
def cert(tmp_path_factory: pytest.TempPathFactory) -> Any:
    folder = tmp_path_factory.mktemp("cert")
    (folder / "cnf").write_text("[req]\ndistinguished_name=n\nx509_extensions=e\n[n]\n[e]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "key", "-out", "pem", "-subj", "/CN=test", "-days", "2", "-config", "cnf"],
                   cwd=folder, check=True, capture_output=True)
    return folder / "pem"


@pytest.mark.parametrize("name", ["redis", "mqtt", "nats"])
def test_tls_needs_a_certificate_that_the_computer_trusts(cert: Any, name: str) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, cert.with_name("key"))
    keys: list[bytes] = []

    async def serve(reader: Any, writer: Any) -> None:
        try:
            if name == "redis":
                keys.append(await reader.readuntil(b"pw\r\n"))
                writer.write(b"+OK\r\n")
                await reader.readuntil(b"hello\r\n")
                writer.write(b"$3\r\n1-0\r\n")
            elif name == "mqtt":
                keys.append(await reader.readuntil(b"pw"))
                writer.write(b"\x20\x03\x00\x00\x00")
                await reader.readuntil(b"hello")
                writer.write(b"\x40\x02\x00\x01")
            else:
                writer.write(NATS_INFO)
                await writer.start_tls(context)  # NATS starts TLS after its first line
                keys.append(await reader.readuntil(b"PING\r\n"))
                writer.write(b"PONG\r\n")
                await reader.readuntil(b"PING\r\n")
                writer.write(b"PONG\r\n")
            await writer.drain()
        except (OSError, EOFError):
            pass
        finally:
            writer.close()

    async def main(ca: str) -> Any:
        listening = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=None if name == "nats" else context)
        async with listening:
            broker: Any = {"redis": Redis, "mqtt": Mqtt, "nats": Nats}[name](ca_file=ca)
            scheme = {"redis": "rediss", "mqtt": "mqtts", "nats": "tls"}[name]
            req = broker.canonicalize(request(name, base=f"{scheme}://127.0.0.1:{listening.sockets[0].getsockname()[1]}", text="hello"))
            return await broker.send(req, "ann:pw", "k", 5)
    refused = asyncio.run(main(""))
    assert refused.effect == "none" and "certificate" in refused.body and "ca_file" in refused.body and keys == []
    assert asyncio.run(main(str(cert))).effect == "applied" and len(keys) == 1


# Kafka, with the interface of kafka-python and no server. test_live.py has the real one

class Part(NamedTuple):
    topic: str
    partition: int


class Row(NamedTuple):
    topic: str
    partition: int
    offset: int
    timestamp: int
    key: bytes | None
    value: bytes | None
    headers: list[tuple[str, bytes]]


def _module() -> Any:
    return types.ModuleType("kafka")


class FakeKafka:
    def __init__(self) -> None:
        self.rows: list[Row] = []
        self.made: list[dict[str, Any]] = []
        self.sent: list[Any] = []
        self.commits: list[Any] = []
        self.fail: Any = None
        fake = self

        class KafkaError(Exception): ...

        class MessageSizeTooLargeError(KafkaError): ...

        class Producer:
            def __init__(self, **settings: Any) -> None:
                fake.made.append(settings)

            def partitions_for(self, topic: str) -> set[int]:
                return {0} if topic == "orders" else set()

            def send(self, topic: str, **row: Any) -> Any:
                fake.sent.append((topic, row))

                def get(timeout: float) -> Any:
                    if fake.fail:
                        raise fake.fail("no answer")
                    return types.SimpleNamespace(partition=0, offset=7)
                return types.SimpleNamespace(get=get)

            def close(self, timeout: float) -> None: ...

        class Consumer:
            def __init__(self, **settings: Any) -> None:
                fake.made.append(settings)
                self.at = {0: 0, 1: 0}

            def partitions_for_topic(self, topic: str) -> set[int]:
                return {0, 1} if topic == "orders" else set()

            def beginning_offsets(self, parts: Any) -> Any:
                return dict.fromkeys(parts, 0)

            def end_offsets(self, parts: Any) -> Any:
                return {part: sum(row.partition == part.partition for row in fake.rows) for part in parts}

            def assign(self, parts: Any) -> None: ...
            def subscribe(self, topics: Any) -> None: ...

            def seek(self, part: Part, offset: int) -> None:
                self.at[part.partition] = offset

            def position(self, part: Part) -> int:
                return self.at[part.partition]

            def poll(self, timeout_ms: int, max_records: int | None = None) -> Any:
                found = [row for row in fake.rows if row.offset >= self.at[row.partition]][:max_records]
                for row in found:
                    self.at[row.partition] = row.offset + 1
                return {"all": found}

            def commit(self, offsets: Any) -> None:
                fake.commits.append(offsets)

            def close(self, autocommit: bool) -> None: ...

        self.module = _module()
        self.module.errors = types.SimpleNamespace(KafkaError=KafkaError, MessageSizeTooLargeError=MessageSizeTooLargeError)
        self.module.KafkaProducer, self.module.KafkaConsumer, self.module.TopicPartition = Producer, Consumer, Part
        self.module.OffsetAndMetadata = lambda offset, metadata, epoch: offset


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeKafka:
    made = FakeKafka()
    monkeypatch.setitem(sys.modules, "kafka", made.module)
    return made


def kafka(op: str, topic: str = "orders", secret: str | None = "ann:pw", broker: Any = None, **args: Any) -> Any:
    broker = broker or Kafka()
    return asyncio.run(broker.send(broker.canonicalize(request("kafka", op, topic, "kafka://localhost:9092", **args)), secret, "key-1", 5))


def test_kafka_publish(fake: FakeKafka) -> None:
    reply = kafka("PUBLISH", json={"a": 1}, key="7", headers={"h": "v"})
    assert (reply.effect, reply.body["id"]) == ("applied", "0:7")
    assert fake.sent == [("orders", {"value": b'{"a":1}', "key": b"7", "headers": [("id", b"key-1"), ("h", b"v")]})]
    made = fake.made[0]
    assert (made["security_protocol"], made["sasl_mechanism"], made["sasl_plain_username"], made["acks"]) == ("SASL_PLAINTEXT", "SCRAM-SHA-512", "ann", "all")
    assert kafka("PUBLISH", "missing", text="a").effect == "none" and len(fake.sent) == 1
    fake.fail = fake.module.errors.KafkaError
    assert kafka("PUBLISH", text="a").effect == "unknown"
    fake.fail = fake.module.errors.MessageSizeTooLargeError
    assert kafka("PUBLISH", text="a").effect == "none"


def test_kafka_reads(fake: FakeKafka) -> None:
    fake.rows = [Row("orders", 0, 0, 10, b"k", b'{"n":0}', []), Row("orders", 1, 0, 20, None, b"x" * 50, [("h", b"v")]), Row("orders", 0, 1, 30, None, None, [])]
    seen = kafka("PEEK", limit=2, broker=Kafka(max_bytes=20)).body["messages"]
    assert [row["id"] for row in seen] == ["1:0", "0:1"] and seen[0]["too_big"] is True and seen[1]["text"] == "" and fake.commits == []
    taken = kafka("CONSUME", limit=1).body["messages"]
    assert taken[0]["json"] == {"n": 0} and taken[0]["headers"] == {"key": "k"}
    assert fake.commits == [{Part("orders", 0): 1}] and fake.made[-1]["group_id"] == "unop" and fake.made[-1]["enable_auto_commit"] is False


@pytest.mark.parametrize(("broker", "module"), [(Kafka, "kafka"), (Amqp, "pika")])
def test_a_missing_library_has_a_hint(broker: type[Any], module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, module, None)
    mine = broker()
    reply = asyncio.run(mine.send(mine.canonicalize(request(mine.name, text="a")), None, "k", 5))
    assert reply.effect == "none" and f"unop-queue[{mine.name}]" in str(reply.body)


def test_all_brokers_are_exported() -> None:
    assert {getattr(unop_queue, name).name for name in unop_queue.__all__} == {"redis", "nats", "mqtt", "amqp", "kafka"}
