# unop-syslog

Syslog for `unop`, in the format RFC 5424. Start a run from a message of a server, a firewall, or a switch. Send the events of your runs to Splunk, Sentinel, Graylog, or rsyslog.

It uses only the standard library of Python: UDP, TCP, and TLS.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`, and the message is the example in `[vars]`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
trigger = "syslog"

[workflow]
name = "try-syslog"

[plugins.syslog]
listen = "udp://127.0.0.1:5514"
severity = "err"
apps = ["sshd"]

[vars.event]
host = "web-1"
app = "sshd"
severity = "err"
message = "error: maximum authentication attempts exceeded for root"

[connections.desk]
base_url = "https://desk.example.com"
methods = ["POST", "DELETE"]
paths = ["/tickets", "/tickets/*"]
secret_ref = "env://DESK_TOKEN"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-syslog"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("remove_ticket")
async def remove_ticket(ctx: StepContext, data: dict) -> None:
    await ctx.request("desk", "DELETE", f"/tickets/{data['id']}")


@wf.step("open_ticket")
async def open_ticket(ctx: StepContext) -> str:
    event = ctx.vars["event"]
    title = f"{event['host']}: {event['message']}"
    reply = await ctx.request("desk", "POST", "/tickets", json={"title": title}, undo="remove_ticket")
    ctx.record_undo(reply.call_id, {"id": reply.body["id"]})
    return reply.body["id"]
EOF
echo '{"POST *": {"body": {"id": "T-7"}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set your own `base_url` and `DESK_TOKEN`. Then use `unop listen workflow.py`, and send a message from a second terminal:

```bash
logger --rfc5424 --server 127.0.0.1 --port 5514 --udp --priority auth.err --tag sshd "a test"
```

`logger` is a program of Linux. A message starts only a workflow that you accepted, and it never approves an action.

## Start a run for each message

```toml
trigger = "syslog"

[plugins.syslog]
listen = "tls://0.0.0.0:6514"
sources = ["10.0.5.0/24"]
severity = "err"
facilities = ["auth", "authpriv"]
hosts = ["fw-*"]
apps = ["sshd", "sudo"]
cert_file = "/etc/unop/syslog.pem"
key_file = "/etc/unop/syslog.key"
client_ca_file = "/etc/unop/devices-ca.pem"
```

- `sources` is necessary if other computers can send to the address. unop drops a message from a different address.
- `severity` permits this level and all worse ones: `emerg`, `alert`, `crit`, `err`, `warning`, `notice`, `info`, `debug`.
- An empty list permits all values. In `hosts` and `apps`, `*` matches all characters.
- The sender of a UDP message can be false, and so can `host` and `app` in each message. For a workflow that changes something important, use `tls://` with `client_ca_file`: then each device needs a certificate.

The workflow gets the message as `ctx.vars["event"]`:

| Key | Example |
| --- | --- |
| `facility`, `severity`, `level` | `"auth"`, `"err"`, `3` |
| `timestamp`, `host`, `app`, `procid`, `msgid` | A text, or `None` if the message has `-` |
| `data` | The structured data: `{"exampleSDID@32473": {"iut": "3"}}`. A name that comes two times gives a list |
| `message` | The text |
| `sender` | The address of the computer that sent it |

One run works at a time, and 1000 messages can wait. If more come, unop drops them and shows the number. Syslog has no answer to the sender, thus a message is lost while `unop listen` does not run. For messages that must not get lost, put a broker between them: see `unop docs queue`.

## Send the events of your runs

```toml
events = ["syslog"]

[plugins.syslog]
url = "tls://logs.example.com:6514"
facility = "local0"
```

The log server gets one message for each event. The fields are in the structured data, and the text has the most important ones:

```text
<131>1 2026-12-30T10:15:00.123Z ops-1 unop 4711 run.FAILED [unop@32473 event="run.FAILED" seq="12" run_id="20261230-101455-1a2b3c4d" workflow="nightly" error="disk full"] run.FAILED workflow=nightly error=disk full
```

- By default, unop sends approvals, the start and the end of runs, failed steps, kills, and each request that was applied. `events = ["*"]` sends all.
- The arguments of a request stay in the journal. unop sends the operation and the target only.
- `run.FAILED` has the severity `err`, `control.kill` has `crit`, `step.failed` has `warning`, `approval.requested` has `notice`, and all others have `info`.
- With `udp://` and `tcp://`, all computers on the way can read the events. Use `tls://` in a network that you do not control.

## Reference

| Key in `[plugins.syslog]` | Default |
| --- | --- |
| `listen` | None. `udp://HOST:PORT`, `tcp://HOST:PORT`, or `tls://HOST:PORT`. Ports: 514, 601, 6514 |
| `sources`, `facilities`, `hosts`, `apps` | Empty |
| `severity` | `warning` |
| `max_bytes` | 8192, for one message |
| `cert_file`, `key_file` | None. For `listen` with TLS, and for a log server that asks for a certificate |
| `client_ca_file` | None. Then each sender needs a certificate of this CA |
| `url` | None. The log server |
| `events` | `["approval.*", "run.*", "control.*", "step.failed", "call.APPLIED"]` |
| `facility`, `app` | `local0`, `unop` |
| `ca_file` | None. A PEM file for a private CA of the log server |

- On TCP and TLS, unop reads messages with their size in front and messages with a line break at the end (RFC 6587). It sends the size.
- The older format RFC 3164 has no clear fields. unop refuses it. A relay such as rsyslog can convert it.
- A user without special rights cannot open a port below 1024. Use 5514, and let the firewall or rsyslog send the messages there.
