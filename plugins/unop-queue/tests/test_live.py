"""The same proof with each real broker. UNOP_TEST_BROKERS=redis=HOST:PORT,nats=HOST:PORT,mqtt=...,amqp=...,kafka=...
Each broker needs the user unop with the password test-secret, except kafka. NATS needs JetStream."""

import asyncio
import json
import os
import time
import uuid
from typing import Any

import pytest
import unop_queue
from unop.contracts import Json, Request

REAL = dict(item.split("=", 1) for item in os.environ.get("UNOP_TEST_BROKERS", "").split(",") if item)
SECRET = "unop:test-secret"
BROKERS = {"redis": unop_queue.Redis, "nats": unop_queue.Nats, "mqtt": unop_queue.Mqtt, "amqp": unop_queue.Amqp, "kafka": unop_queue.Kafka}


def make(name: str, **table: Any) -> Any:
    if name not in REAL:
        pytest.skip(f"needs UNOP_TEST_BROKERS with {name}")
    return BROKERS[name](**{f"allow_insecure_{name}": True}, **table)


def ask(broker: Any, op: str, topic: str, secret: str | None = "", **args: Json) -> Any:
    name = broker.name
    secret = (None if name == "kafka" else SECRET) if secret == "" else secret
    req = broker.canonicalize(Request("q", op, f"{name}://{REAL[name]}/{topic}", args))
    return asyncio.run(broker.send(req, secret, f"key-{uuid.uuid4().hex}", 25))


def prepare(name: str, topic: str) -> None:
    """A queue, a stream of JetStream, and a topic of Kafka must exist first."""
    host, _, port = REAL[name].partition(":")
    if name == "amqp":
        import pika
        connection = pika.BlockingConnection(pika.ConnectionParameters(host, int(port), credentials=pika.PlainCredentials("unop", "test-secret")))
        connection.channel().queue_declare(topic, durable=True)
        connection.close()
    elif name == "kafka":
        from kafka.admin import KafkaAdminClient, NewTopic  # type: ignore[import-untyped]
        admin = KafkaAdminClient(bootstrap_servers=REAL[name])
        admin.create_topics([NewTopic(topic, num_partitions=1, replication_factor=1)])
        admin.close()
    elif name == "nats":
        async def create() -> None:
            broker = make("nats")
            link: Any = await broker.open(broker._login(f"nats://{REAL[name]}", SECRET), 10)
            await link._api(f"STREAM.CREATE.{topic}", {"name": topic, "subjects": [f"{topic}.>", topic]})
            await link.close()
        asyncio.run(create())


def topic_of(name: str) -> str:
    topic = f"t{uuid.uuid4().hex[:10]}"
    prepare(name, topic)
    return topic


@pytest.mark.parametrize("name", ["redis", "amqp", "kafka"])
def test_a_queue_keeps_messages_until_somebody_takes_them(name: str) -> None:
    broker, topic = make(name, existing=True), topic_of(name)
    for number in range(3):
        sent = ask(broker, "PUBLISH", topic, json={"number": number}, headers={"source": "test"})
        assert sent.effect == "applied", sent
    for _ in range(2):  # PEEK takes nothing
        seen = ask(broker, "PEEK", topic, limit=3)
        assert [row["json"]["number"] for row in seen.body["messages"]] == [0, 1, 2], seen
    first = ask(broker, "CONSUME", topic, limit=2, wait_s=12)
    assert [row["json"]["number"] for row in first.body["messages"]] == [0, 1], first
    assert first.body["messages"][0]["headers"]["source"] == "test"
    rest = ask(broker, "CONSUME", topic, limit=5, wait_s=6)
    assert [row["json"]["number"] for row in rest.body["messages"]] == [2], rest


@pytest.mark.parametrize("version", ["5", "3.1.1"])
def test_mqtt_keeps_one_retained_message(version: str) -> None:
    broker, topic = make("mqtt", version=version), f"plant/{uuid.uuid4().hex}/temperature"
    assert ask(broker, "PEEK", topic, wait_s=0.5).body == {"messages": []}
    assert ask(broker, "PUBLISH", topic, text="81.5", retain=True).effect == "applied"
    assert ask(broker, "PEEK", topic).body["messages"][0]["text"] == "81.5"


def test_nats_with_jetstream() -> None:
    broker, topic = make("nats", jetstream=True), topic_of("nats")
    sent = ask(broker, "PUBLISH", topic, json={"a": 1}, headers={"source": "test"})
    assert sent.effect == "applied" and sent.body["id"] == f"{topic}:1", sent
    [row] = ask(broker, "PEEK", topic).body["messages"]
    assert (row["json"], row["headers"]["source"], row["id"]) == ({"a": 1}, "test", f"{topic}:1")
    none = ask(broker, "PUBLISH", "nobody.listens", text="a")
    assert none.effect == "none" and "no stream" in str(none.body)


@pytest.mark.parametrize("name", list(BROKERS))
def test_a_wrong_password_changes_nothing_and_stays_hidden(name: str) -> None:
    if name == "kafka":
        pytest.skip("the test broker has no users")
    broker = make(name)
    reply = ask(broker, "PUBLISH", "a", secret="unop:wrong-secret-9", text="x")
    assert reply.effect == "none" and "wrong-secret-9" not in str(reply.body), reply


@pytest.mark.parametrize("name", ["amqp", "kafka"])
def test_a_topic_that_does_not_exist_is_a_clean_error(name: str) -> None:
    reply = ask(make(name), "PUBLISH", "does-not-exist", text="x")
    assert reply.effect == "none", reply


@pytest.mark.parametrize("name", [*BROKERS, "mqtt-3.1.1", "nats-core"])
def test_the_trigger_starts_one_run_for_each_message(name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    kind, _, variant = name.partition("-")
    more: dict[str, Any] = {"version": "3.1.1"} if variant == "3.1.1" else {"jetstream": True} if name == "nats" else {}
    more |= {"client_id": f"unop-{uuid.uuid4().hex[:8]}"} if kind == "mqtt" else {}
    make(kind)  # skip here
    topic = topic_of(kind)
    monkeypatch.setenv("BROKER_LOGIN", SECRET)
    broker = make(kind, url=f"{kind}://{REAL[kind]}", topics=[topic], max_bytes=1000, existing=kind != "mqtt", **({} if kind == "kafka" else {"secret_ref": "env://BROKER_LOGIN"}), **more)
    sender = make(kind)
    got: list[Any] = []

    async def main() -> None:
        async def dispatch(event: Any) -> Any:
            got.append(event)
            return {"state": "SUCCEEDED"}
        task = asyncio.ensure_future(broker.listen(dispatch))
        await asyncio.sleep(5 if kind == "kafka" else 1)
        sent_one: tuple[dict[str, Json], ...] = ({"json": {"n": 1}}, {"text": "x" * 2000}, {"json": {"n": 2}})
        for args in sent_one:
            req = sender.canonicalize(Request("q", "PUBLISH", f"{kind}://{REAL[kind]}/{topic}", args))
            sent = await sender.send(req, None if kind == "kafka" else SECRET, uuid.uuid4().hex, 20)
            assert sent.effect == "applied", sent
        end = time.monotonic() + 25
        while len(got) < 2 and time.monotonic() < end and not task.done():
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.5)
        began = time.monotonic()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert time.monotonic() - began < 6
    asyncio.run(main())
    assert [event["json"] for event in got] == [{"n": 1}, {"n": 2}]
    assert got[0]["topic"] == topic and got[0]["broker"] == kind and not any(key.startswith(":") for key in got[0]["headers"])
    assert "2000 bytes" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["redis", "nats", "mqtt", "amqp", "kafka"])
def test_a_message_comes_again_after_a_crash_of_the_run(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    make(name)
    topic = topic_of(name)
    monkeypatch.setenv("BROKER_LOGIN", SECRET)
    more: dict[str, Any] = {"jetstream": True} if name == "nats" else {"client_id": f"unop-{uuid.uuid4().hex[:8]}"} if name == "mqtt" else {}
    monkeypatch.setattr("unop_queue.nats.ACK_S", 3)
    broker = make(name, url=f"{name}://{REAL[name]}", topics=[topic], existing=name != "mqtt", **({} if name == "kafka" else {"secret_ref": "env://BROKER_LOGIN"}), **more)
    got: list[Any] = []

    async def main() -> None:
        async def stuck(event: Any) -> Any:
            got.append(event)
            await asyncio.sleep(60)

        async def works(event: Any) -> Any:
            got.append(event)
            return {"state": "SUCCEEDED"}
        first = asyncio.ensure_future(broker.listen(stuck))
        await asyncio.sleep(5 if name == "kafka" else 1)
        req = make(name).canonicalize(Request("q", "PUBLISH", f"{name}://{REAL[name]}/{topic}", {"json": {"n": 1}}))
        assert (await make(name).send(req, None if name == "kafka" else SECRET, "k", 20)).effect == "applied"
        await _until(lambda: len(got) == 1)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        second = asyncio.ensure_future(broker.listen(works))
        await _until(lambda: len(got) == 2)
        await asyncio.sleep(1)
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        third = asyncio.ensure_future(broker.listen(works))  # the message is complete now
        await asyncio.sleep(6 if name == "kafka" else 4)
        third.cancel()
        await asyncio.gather(third, return_exceptions=True)
    asyncio.run(main())
    assert [event["json"] for event in got] == [{"n": 1}, {"n": 1}]


async def _until(true: Any) -> None:
    async with asyncio.timeout(40):
        while not true():
            await asyncio.sleep(0.1)


@pytest.mark.parametrize("name", list(BROKERS))
def test_the_event_sink_sends_no_arguments_and_no_secret(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    make(name)
    topic = topic_of(name)
    monkeypatch.setenv("BROKER_LOGIN", SECRET)
    more: dict[str, Any] = {"jetstream": True} if name == "nats" else {}
    broker = make(name, url=f"{name}://{REAL[name]}", to=topic, **({} if name == "kafka" else {"secret_ref": "env://BROKER_LOGIN"}), **more)
    payload = {"run_id": "r1", "workflow": "w", "step": "s", "error": "it failed" if name == "kafka" else "login test-secret failed", "request": {"op": "POST", "target": "https://example.com/a", "args": {"iban": "private"}}}
    listener: Any = None
    if name == "mqtt":  # MQTT keeps nothing: listen first
        async def both() -> Any:
            req = broker.canonicalize(Request("q", "CONSUME", f"mqtt://{REAL[name]}/{topic}", {"wait_s": 4}))
            waiting = asyncio.ensure_future(broker.send(req, SECRET, "k", 20))
            await asyncio.sleep(0.7)
            await broker.emit(1, "attempt.FAILED_CLEAN", payload)
            return await waiting
        listener = asyncio.run(both())
    else:
        asyncio.run(broker.emit(1, "attempt.FAILED_CLEAN", payload))
        asyncio.run(broker.emit(2, "attempt.STARTED", payload))
    reply = listener or ask(broker, "PEEK", topic, limit=1)
    [row] = reply.body["messages"]
    assert (row["json"]["event"], row["json"]["action"]) == ("step.failed", "POST https://example.com/a")
    assert "private" not in json.dumps(row) and "test-secret" not in json.dumps(row)
