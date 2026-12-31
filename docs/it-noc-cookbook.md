# Operations cookbook

Short recipes. Replace the example names. `unop docs` has more on each topic.

## A webhook starts a workflow

In the workflow file, or without `tool.unop.` in its `config.toml`:

```toml
[tool.unop.webhook]
enabled = true                          # without this, there is no webhook
name = "disk"                           # optional. Default: the workflow name
secret_ref = "env://NOC_HOOK_SECRET"    # unop-daemon reads it. unop check shows only this name
```

The operator can do this without a change of the workflow. This table wins over a workflow file with the same name:

```toml
# ~/.config/unop/daemon.toml
[webhooks.disk]
path = "noc-disk-remediation/workflow.py"   # relative to --root
secret_ref = "env://NOC_HOOK_SECRET"
```

Accept the version first. The daemon cannot do this:

```bash
unop check noc-disk-remediation/workflow.py --accept
```

```bash
unop-daemon --root .
```

Send a signed request. The workflow reads the JSON as `ctx.vars["event"]`:

```bash
body='{"host":"db-1"}'; now=$(date +%s)
sig=$(printf '%s.%s' "$now" "$body" | openssl dgst -sha256 -hmac "$NOC_HOOK_SECRET" | sed 's/^.* //')
curl http://127.0.0.1:7070/hooks/disk -H "X-Unop-Timestamp: $now" -H "X-Unop-Signature: sha256=$sig" -d "$body"
```

If your alert tool cannot sign with this format, put a small relay in front of it. Text in an alert is data: a person can write it. Give it to
a model only as `context`, and never use it to make a path.

## Test a workflow from a different program

A dry run sends nothing. The version must be accepted, as for a real run:

```bash
curl http://127.0.0.1:7070/api/runs -H "Authorization: Bearer $(cat ~/.config/unop/daemon.token)" \
  -d '{"path": "noc-disk-remediation/workflow.py", "vars": {"host": "db-1"}, "dry_run": true, "fixtures": {}}'
```

`GET /api/openapi.json` describes each address. A client generator or an API gateway can read it. Through a hub, use
`/api/nodes/<node>/runs`.

## A command on a server

```toml
[connections.web]
type = "ssh"
base_url = "ssh://ops@web-1.example.com"
methods = ["EXEC"]
paths = ["systemctl status nginx", "systemctl restart nginx"]
```

```python
await ctx.request("web", "EXEC", "systemctl restart nginx", irreversible=True)
```

Each command asks for approval. For `status`, the operator can set `gates = { EXEC = "allow" }` on a different connection that has only that path.

## A secret from Vault

```toml
[connections.itsm]
base_url = "https://itsm.example.com"
methods = ["GET", "POST", "DELETE"]
paths = ["/v1/changes", "/v1/changes/*"]
secret_ref = "vault://secret/data/itsm#token"
```

```bash
export VAULT_ADDR=https://vault.example.com:8200
```

Set `VAULT_TOKEN` in the environment also. For several workflows, put the connection in a connection pack: a TOML file that each `config.toml` names in `packs`. See `unop docs packs`.

## A change that can be undone

```python
@wf.undo("cancel_change")
async def cancel_change(ctx, data):
    await ctx.request("itsm", "DELETE", f"/v1/changes/{data['id']}", irreversible=True)

@wf.step("open_change")
async def open_change(ctx):
    return (await ctx.request("itsm", "POST", "/v1/changes", undo="cancel_change", json={"title": "Clean the disk"})).body
```

```bash
unop rollback RUN_ID
```

The undo handlers run in the opposite order. An undo can fail. The state is then `ROLLBACK_FAILED`, and the log has the reason.

## A codeword for each dangerous action

```toml
# ~/.config/unop/policy.toml. It applies to all workflows of this user
approval = "codeword"
```

```bash
python -m unop_codeword new --run RUN_ID
```

```bash
unop resume RUN_ID
```

`unop` asks for the word. One word approves one action. `unop approve` cannot grant it.

## A security key for each dangerous action

```bash
python -m unop_fido2 enroll --principal alice     # makes a key and registers it. It asks first
```

```toml
# ~/.config/unop/policy.toml
approval = "fido2"
```

Start the run in a terminal and touch the key. Without a terminal, the run waits, and `unop resume RUN_ID` asks again. The journal records `alice` and the
digest of the signature. On a Mac, `approval = "touchid"` asks for your finger, but gives no signature.

## Two methods, or a second method after one minute

```toml
# ~/.config/unop/policy.toml
approval = "compose"

[plugins.compose]
all = ["opa", "gate:person"]          # the policy server and a person

[plugins.compose.gates.person]
escalate = { primary = "touchid", timeout_s = 60, fallback = "codeword" }

[plugins.opa]
url = "http://127.0.0.1:8181/v1/data/unop/decision"
```

The other gates are `any = [...]`, `quorum = { required = 2, drivers = [...] }`, and `workflow = { path = "~/verify.py" }`. The [README of
unop-gates](../plugins/unop-gates/README.md) has the exact results.
For two of three persons on a web page, use [this recipe](multi-human-approvals.md).

## Ask before a step continues

```python
@wf.step("failover")
async def failover(ctx) -> str:
    if not await ctx.approve("Move the traffic of db-1 to db-2. The error rate is 12 %."):
        return "not approved: nothing changed"
    await ctx.request("lb", "POST", "/pools/db/active", undo="move_back", member="db-2")
    return "moved"
```

Without a terminal, the run waits with exit code 75. The `POST` still needs its own approval, unless an operator rule permits it. To also need a
security key for this question, use `ctx.approve("...", driver="fido2")`.

## Do several checks at the same time

Without `@wf.main`, a route can start parallel branches. In the `[tool.unop]` block, use `[[tool.unop.routes]]`:

```toml
[[routes]]
from = "release"
to = ["check_api", "check_web"]     # a list: one parallel branch for each step
join = "all"                        # the default. "any": the first branch that succeeds
join_to = "report"                  # a later step, or end. Default: the step after the last step of the branches
```

| `join` | The run continues | A branch fails |
| --- | --- | --- |
| `"all"` | After all branches | The run fails. `unop` stops the branches that still work, and undoes their calls. For all other calls, use `unop rollback` |
| `"any"` | After the first branch that succeeds. `unop` stops the other branches and undoes their calls | The other branches continue. If all fail, the run fails |

`unop` can undo only a call with an undo handler. If the list is the last part of the workflow, the output of the run has the output of each
branch by the name of its first step. [This example](../examples/parallel-release-check) checks three services.

## Block changes during a freeze

`hooks.toml` beside the workflow:

```toml
[[hooks]]
on = "call.before"
match = "POST *"
command = ["python3", "freeze_guard.py"]
```

The script refuses if it prints `{"decision": "deny", "reason": "change freeze"}` or stops with exit code 2. The guard runs before the
approval. A hook does not run for an undo.

## Correct a run, or stop it

| Need | Command |
| --- | --- |
| Tell the model something | `unop steer RUN_ID "Use the maintenance window at 22:00"`. The next model call gets it |
| Wait | `unop pause RUN_ID`, then `unop resume RUN_ID` |
| Stop one run | `unop kill RUN_ID` |
| Stop all runs of this directory and block new ones | `unop kill --all`, later `unop rearm` |

## Messages in a chat

```toml
# in the [tool.unop] block or config.toml
events = ["http"]

[plugins.http]
url = "https://ntfy.example.com/ops"
format = "ntfy"      # also slack, discord, json
events = ["approval.requested", "run.FAILED", "run.SUCCEEDED"]
```

## Time and tokens of each run

```bash
unop runs --json | jq '.[] | {run_id, state, duration_ms, wait_ms, exec_ms, input_tokens, output_tokens, reported_model}'
```

| Key | Meaning |
| --- | --- |
| `started_at`, `ended_at` | Seconds since 1970-01-01 UTC |
| `duration_ms` | The time from the start to the end: `wait_ms` plus `exec_ms` |
| `wait_ms` | The time in which a person had to decide or to resume the run |
| `exec_ms` | The time in which the run worked |
| `input_tokens`, `output_tokens` | The sum of all agent calls, as the model server reported it |
| `reported_model` | The model that the server reported |

`null` means: not measured, or not ended. `unop` has no prices and calculates no cost.

## Keep the journal small

`unop` deletes no run without a command. First write the finished runs to an archive, then delete the old ones:

```bash
unop journal archive
```

```bash
unop journal prune
```

`archive` writes one compressed file in `.runtime/archive/` and deletes nothing. `prune` cannot be undone. A deleted run has no replay and no rollback. It says how many of the deleted
runs are in no archive. A run that waits, or that needs a person, always stays. `--before 30d` selects a different age. `unop verify-log` also checks the archives in this directory.

The operator can change the defaults:

```toml
# ~/.config/unop/policy.toml
[retention]
hot_days = 90                       # both commands use runs without an event for 90 days. 0: no limit of the age
max_hot_bytes = 5368709120          # then prune deletes the oldest finished runs above this size. 0: no limit
compression = "gzip"                # none, gzip, xz, or a plugin compress:<name>
archive_dir = ".runtime/archive"
# archive = "NAME"                  # a plugin archive:<name> that copies each archive to a different storage
```

This repository has no plugin for `compress:` or `archive:`. [Make a plugin](plugin-authoring.md#the-kernel-seams) shows the two protocols. To do this each night, start the commands with the scheduler of your system.

## Logs to Splunk, Vector, or Loki

`unop logs` reads the journal of this directory. `--jsonl` prints one JSON object for each event, with `seq`, `type`, `at`, `step`, `request`, and
`error`. `-f` waits for new events and stops at the end of the run. Secret values are redacted.

```bash
unop logs RUN_ID -f --jsonl
```

Splunk, HTTP Event Collector:

```bash
unop logs RUN_ID --jsonl | jq -c '{event: ., sourcetype: "unop", time: .at}' |
  curl https://splunk.example.com:8088/services/collector/event -H "Authorization: Splunk $HEC_TOKEN" --data-binary @-
```

Vector reads standard input. This file sends the events to Loki:

```toml
# vector.toml
[sources.unop]
type = "stdin"
decoding.codec = "json"

[sinks.loki]
type = "loki"
inputs = ["unop"]
endpoint = "https://loki.example.com"
encoding.codec = "json"
labels = { app = "unop", workflow = "{{ workflow }}" }
```

```bash
unop logs RUN_ID -f --jsonl | vector --config vector.toml
```

To send the events of all runs, use the `json` format of [`unop-events`](../plugins/unop-events) in `workspace.toml`. Use `seq` with
`--after` to continue an export: `unop logs RUN_ID --jsonl --after 120`.

**Not tested:** the commands were tested up to `jq`. No test used a real Splunk, Vector, or Loki.
