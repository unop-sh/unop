# unop-queue

Send messages to Redis Streams, NATS, RabbitMQ, MQTT, and Kafka, read them, start runs from them, and publish the events of a run. The policy decides the topic of each message.

Redis, NATS, and MQTT need only the standard library.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-queue"

[connections.plant]
type = "mqtt"
base_url = "mqtts://broker.example.com"
methods = ["PEEK", "PUBLISH"]
paths = ["plant/pump-1/*"]
secret_ref = "env://MQTT_LOGIN"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-queue"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("start_pump")
async def start_pump(ctx: StepContext, data: dict[str, str]) -> None:
    await ctx.request("plant", "PUBLISH", "plant/pump-1/command", json={"set": data["set"]}, irreversible=True)


@wf.step("protect")
async def protect(ctx: StepContext) -> str:
    seen = await ctx.request("plant", "PEEK", "plant/pump-1/temperature")
    if float(seen.body["messages"][0]["text"]) < 80:
        return "normal"
    sent = await ctx.request("plant", "PUBLISH", "plant/pump-1/command", json={"set": "stop"}, undo="start_pump")
    ctx.record_undo(sent.call_id, {"set": "run"})
    return "stopped"
EOF
cat > fixtures.json <<'EOF'
{
  "PEEK *": {"body": {"messages": [{"topic": "plant/pump-1/temperature", "text": "91.5"}]}},
  "PUBLISH *": {"body": {"topic": "plant/pump-1/command", "size": 14}}
}
EOF
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set `MQTT_LOGIN` to `user:password`, then use `unop run workflow.py`.

## The brokers

| `type` | `base_url` | The path is | Install |
| --- | --- | --- | --- |
| `redis` | `redis://`, `rediss://` (TLS), port 6379 | A stream | `unop-queue` |
| `nats` | `nats://`, `tls://`, port 4222 | A subject | `unop-queue` |
| `mqtt` | `mqtt://` port 1883, `mqtts://` port 8883 (TLS) | A topic, such as `plant/pump-1/temperature` | `unop-queue` |
| `amqp` | `amqp://` port 5672, `amqps://` port 5671 (TLS) | A queue. For `PUBLISH` also `EXCHANGE/ROUTING.KEY` | `unop-plugins[queue]`, with `pika` |
| `kafka` | `kafka://`, `kafkas://` (TLS), port 9092 | A topic | `unop-plugins[queue]`, with `kafka-python` |

`secret_ref` has `user:password`. With the user in the address, such as `redis://ann@redis.example.com`, it has only the password. NATS also takes a token.

## Send and read

```python
sent = await ctx.request("orders", "PUBLISH", "orders", json={"order": 7}, headers={"source": "unop"}, irreversible=True)
seen = await ctx.request("orders", "PEEK", "orders", limit=5)
work = await ctx.request("orders", "CONSUME", "orders", limit=1, wait_s=10)
```

| Broker | `PUBLISH` is complete when | `PEEK` gives | `CONSUME` gives |
| --- | --- | --- | --- |
| `redis` | The stream has the entry | The newest entries | The next entries for `group`. They stay in the stream |
| `nats` | The server has the message | The last message of the stream | What comes in `wait_s`. With `jetstream`, the next messages for `group` |
| `nats` with `jetstream = true` | A stream has it | | |
| `mqtt` | The broker answered (QoS 1) | The retained message | What comes in `wait_s` |
| `amqp` | A queue has it. No queue: an error | The first messages. They go back | The first messages. They leave the queue |
| `kafka` | All replicas have the record | The newest records | The next records for `group`. They stay in the topic |

- `PUBLISH` takes exactly one of `json`, `text`, or `base64`, and `headers`. MQTT also takes `retain`, and Kafka takes `key`. It asks for approval by default.
- `PEEK` and `CONSUME` take `limit` (1 to 100) and `wait_s` (0 to 25). Their class is read, thus the default gate is `allow`.
- `CONSUME` takes a message away from other readers, and from RabbitMQ for all time. If that must ask, set `gates = { CONSUME = "ask" }` in the policy. For work that must not
  be lost, use the trigger: it answers the broker after the run.
- `PEEK` of a quorum queue of RabbitMQ counts as a delivery. After its delivery limit, RabbitMQ removes the message.
- Each message in `body["messages"]` has `topic`, `id`, `headers`, `size`, and one of `json`, `text`, or `base64`.
- A message from a broker is data of somebody else. Check it before a step uses it, and never use it as an instruction for an agent.

## What is refused

- A topic that is not in `paths`, and each wildcard of a broker: `*` and `>` of NATS, `+` and `#` of MQTT.
- The subjects of the server itself: `$JS`, `$SYS`, `_INBOX`, and each MQTT topic that starts with `$`.
- A message of more than `max_bytes`. For a large message that comes in, unop keeps only its size: `{"too_big": true, "size": 900000}`. Kafka and RabbitMQ give the complete message to the
  library first.
- A secret without TLS, except to this computer. For your own network, the operator permits it.

## Start a run for each message

```toml
trigger = "amqp"

[workflow]
name = "orders"

[plugins.amqp]
url = "amqps://rabbit.example.com"
topics = ["orders"]
secret_ref = "env://RABBIT_LOGIN"
```

```bash
unop listen workflow.py
```

The workflow gets the message as `ctx.vars["event"]`. A message starts a workflow that you accepted. It never approves an action.

- One run works at a time. The message leaves the queue after its run stops, whatever its result: the journal has the run. If `unop listen` stops during the run, the broker sends the message again, and a new run starts.
- If the workflow does not start, for example because its code changed after the acceptance, the trigger stops and the message stays.
- If the connection breaks, the trigger connects again after 1 to 60 seconds. A wrong first connection stops it.
- A message of more than `max_bytes` starts no run. RabbitMQ moves it to the dead letter exchange, if the queue has one.

| Broker | To lose no message while the trigger is stopped |
| --- | --- |
| `redis`, `kafka` | Nothing. `group` keeps the position. Two programs with one `group` of Redis need two names in `consumer` |
| `amqp` | Nothing. The queue keeps the messages |
| `nats` | `jetstream = true`, and one stream that has all `topics` |
| `mqtt` | A fixed `client_id`, for each trigger a different one. The broker keeps the messages for 7 days |

`topics` of NATS and MQTT can have wildcards here, such as `orders.*` or `plant/+/temperature`. The topic of the message is in `event["topic"]`.

## Publish the events of a run

```toml
events = ["mqtt"]

[plugins.mqtt]
url = "mqtts://broker.example.com"
to = "unop/events"
events = ["approval.requested", "step.failed", "run.*"]
secret_ref = "env://MQTT_LOGIN"
```

Each event is one JSON object: `event`, `seq`, `run_id`, `workflow`, `step`, `approval`, `error`, `at`, and `action`, which has only the operation and the target. The arguments of a request stay in the journal.

## Reference

| Key in `[plugins.<broker>]` | Default |
| --- | --- |
| `url`, `topics`, `to`, `events`, `secret_ref` | For the trigger and for the events, see above. A connection has its own address and secret |
| `group` | `unop` |
| `existing` | `false`. `true`: a new group also gets the old messages. MQTT: also the retained message |
| `max_bytes` | 262144, for one message |
| `ca_file` | None. A PEM file for a private CA |
| `consumer` | `unop`. Only Redis |
| `jetstream` | `false`. Only NATS |
| `version`, `client_id` | `5` or `3.1.1`, and none. Only MQTT |
| `vhost` | `/`. Only AMQP |
| `sasl` | `SCRAM-SHA-512`, or `SCRAM-SHA-256`, or `PLAIN`. Only Kafka |
| `allow_insecure_redis`, `allow_insecure_nats`, `allow_insecure_mqtt`, `allow_insecure_amqp`, `allow_insecure_kafka` | `false`. `true` sends the secret without TLS to a different computer. In an operator file only |

- unop sends the key of the request with each message, thus a receiver can find a repeated one: the field `id` in Redis, the header `Nats-Msg-Id`, the user property `id` in MQTT 5, `message_id` in AMQP, and the header
  `id` in Kafka. A stream of NATS drops the repeated message itself.
- If the connection breaks during `PUBLISH`, the result is `unknown`, and unop does not send again by itself.
- With MQTT 3.1.1, a broker does not say that it refused a message. Use version 5 to get an error.
- Tested with Redis 7, NATS 2, Eclipse Mosquitto 2, RabbitMQ 3, and Apache Kafka in containers. TLS of Redis, MQTT, and NATS: with a local test server. Not tested: TLS with a real broker,
  SASL of Kafka with a real server, client certificates, and clusters.
