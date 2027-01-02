# unop-daemon

An HTTP API, an event stream, webhooks, and a web page for one or more `unop` workspaces. It needs `unop` and `unop-ui` only.
It also has `unop-remote`, a program for your laptop.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-daemon"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("greet")
async def greet(ctx: StepContext) -> str:
    return "hello"
EOF
unop check workflow.py
unop run workflow.py --dry-run
```

Then, in the same directory:

```bash
unop-daemon --root .
```

Open the printed address. The token is in the printed file.

## Reference

```bash
unop-daemon --root . --port 7070
```

Open the address that it prints. Paste the token from `~/.config/unop/daemon.token`. The page asks again after 7 days (`session_max_s`), or after *Sign out*.

The daemon reads the journal. For each write it starts the `unop` command. Thus policy, acceptance, and approval do not
change. The daemon cannot accept a workflow version. The state `NOT_ACCEPTED` gives the command to run in a terminal.

## More than one workspace

```bash
unop-daemon --workspace noc=/srv/noc --workspace web=/srv/web
```

Or in `~/.config/unop/daemon.toml`:

```toml
[workspaces.noc]
path = "/srv/noc"

[workspaces.web]
path = "/srv/web"
```

Each workspace has its own journal, outputs, stop, and memory of webhook deliveries. The page has a menu for the workspace.

- `/api/workspaces/<name>/...` has all addresses of the table below, for that workspace. `/api/...` is for the default workspace.
- The default is `--root`, with the name `default`. Without `--root`, it is the first named workspace, or this directory if there is none.
- `kill-all` and `rearm` are for one workspace. `POST /api/workspaces/kill-all` stops all of them. Status 207: one did not confirm.
- One token opens all workspaces, and they run with the rights of one user. For a border between persons, start one daemon for each user.

## API

Send `Authorization: Bearer <token>`. An error is `{"error": "..."}`.

| Request | Result |
| --- | --- |
| `GET /api/openapi.json` | OpenAPI 3.1: each address, parameter, and answer |
| `GET /api/workspaces` | `[{name, default, halted}]` |
| `GET /api/workflows` | `[{name, path, steps}]`. A file with an error also has `error` |
| `GET /api/workflows/plan?path=` | The plan of `unop check` |
| `POST /api/runs` `{path, vars}` | `{run_id, state}` |
| `POST /api/runs` `{path, vars, dry_run: true, fixtures}` | The result of `unop run --dry-run --json`, after its end. Nothing is sent, and the journal has no run. Limit: 60 seconds |
| `GET /api/runs?limit=`, `GET /api/runs/<id>` | The newest runs and each run that needs a person, or one run with steps, calls, approvals, and directives |
| `POST /api/runs/<id>/settle` `{calls: {<call_id>: "applied" or "failed"}}` | For a run in `NEEDS_OPERATOR`: say if each call with an unknown effect was done. The run then continues. The journal has your name. Look at the other system first |
| `POST /api/runs/<id>/resume`, `rollback`, `kill`, `pause` | `{run_id, ...}` |
| `GET /api/runs/<id>/events` | The newest 500 events of the run |
| `POST /api/runs/<id>/replay` | `{run_id, result}`: `HIT`, or `STALE` and the changed `component` |
| `POST /api/runs/<id>/fork` `{from}` | `{run_id, state}` |
| `POST /api/runs/<id>/steer` `{message}` | `{run_id}`. The next agent call of the run gets the text. It adds no authority |
| `POST /api/kill-all`, `POST /api/rearm` | `{message}` |
| `POST /api/approvals/<id>` `{grant}` | Records the decision. After the last open decision, the run continues |
| `GET /api/approvals` | The open approvals of all runs |
| `GET /api/sessions` | Your sessions, or those of all users for an admin |
| `POST /api/sessions` `{label, ttl_s}` | Status 201: a lease with its `token`. No later answer has the token |
| `DELETE /api/sessions/<id>`, `POST /api/sessions/revoke-user/<name>`, `POST /api/sessions/revoke-all` | `{revoked}`: the number of sessions that ended. The last two are for an admin |
| `GET /api/connections` | Each workflow with its connections, their addresses, methods, and connection pack. A secret is only the name of its reference |
| `GET /api/audit?limit=` | The newest decisions and changes of all runs, with the person who did each |
| `GET /metrics` | Numbers for Prometheus. See below |
| `GET /api/status` | `{halted}`. After `kill-all`, `true` until `rearm` |
| `GET /api/docs`, `/api/schema`, `/api/skills` | The names of `unop docs`, `unop schema`, `unop skills`. Add `/<name>` for the content |
| `GET /api/templates` | `[{name, summary}]`, as `unop init --list-templates` |
| `POST /api/workflows` | `{name, template}`: a new folder with this name. Status 201. A person must accept the workflow before it runs |
| `GET /api/plugins` | `[{name, provides, source, problem, plugins}]`, as `unop plugin list`. `plugins` has the state of each ID with the rules of the operator |
| `GET /api/plugins?path=P` | `{plugins, guardrails}` for one workflow: which plugins can load, which file switched one off, its packs, its webhook, and the rules of the operator. It has the names of secrets only |
| `POST /api/plugins/toggle` | Body `{"path": ..., "scope": "workspace" or "workflow", "plugin": "connection:ssh", "enabled": false}`, or `"pack": "packs/shared.toml"`. It changes `config.toml` or `[tool.unop]`, never a file of the operator or `workspace.toml`. The new version needs an acceptance, if your rules do not cover it. With users: only an admin |
| `GET /api/events?after=<seq>` | Server-sent events of type `journal`. Without `after`, only new events. A `status` event shows a change of `halted` |

`state` is `NOT_ACCEPTED`, `REFUSED`, `STARTING`, or a run state.

A webhook gets status 202 only if its run starts. If not, for example after "Stop everything", it gets 409 or 503, and the sender can send the same delivery again.

## From your laptop

`unop-remote` works with a daemon or a hub on a different computer. The server needs the package `unop-access`: `uv pip install "unop-plugins[daemon,access]"`.

```bash
unop-remote connect https://unop.example.com --label "my laptop"
```

It asks for your token and exchanges it for a lease, which ends after 8 hours. The laptop keeps only the lease, in `~/.config/unop/remotes.toml` with mode 0600.

```bash
unop-remote status
```

| Command | Use |
| --- | --- |
| `connect URL --label NAME` | Also `--ttl 2d`, `--profile staging`, `--token-ref env://NAME` or `file:///path`, `--workspace NAME`, `--tls-ca FILE`, and `--tls-cert`, `--tls-key` for mTLS |
| `status`, `runs`, `logs RUN_ID -f` | Look |
| `approve ID`, `approve ID --deny`, `rollback RUN_ID` | Act, with the rights of your role |
| `sessions` | The live sessions |
| `disconnect` | End the lease on the server, and forget it here. `--all`: end each of your sessions on this server, also in browsers |
| `revoke SESSION_ID`, `revoke-user NAME`, `revoke-all` | End sessions of others. For an admin |

For more than one server, give each a profile. Then select it with `--remote staging` or `UNOP_REMOTE=staging`.

- `http://` is permitted to this computer only, for example through an SSH tunnel. `--allow-http` permits it to a different computer: each program in that network can then read your token.
- If the server gives no answer, `disconnect` says that the lease did not end, and keeps it. Try again, or end it on the page.
- The README of `unop-access` says when a session ends, and how to keep a person out.

## Metrics

`GET /metrics` gives numbers in the text format of Prometheus. The page shows the same numbers in *Metrics*. Give Prometheus a token of its own. It opens only this address:

```toml
# ~/.config/unop/daemon.toml
metrics_token_ref = "file:///etc/unop/metrics.token"     # or env://NAME. 32 characters or more
```

```yaml
# prometheus.yml
scrape_configs:
  - job_name: unop
    authorization: { credentials_file: /etc/prometheus/unop.token }
    static_configs: [{ targets: ["127.0.0.1:7070"] }]
```

| Name | Use |
| --- | --- |
| `unop_runs_total{workspace,workflow,state}` | How often a run came to a state. `RUNNING`: runs that started |
| `unop_runs_waiting_approval`, `unop_runs_needs_operator`, `unop_runs_running` | Runs in this state now |
| `unop_run_idle_seconds` | The longest time without an event of a run in `RUNNING`. A large value: the run is stuck |
| `unop_step_failures_total{workspace,workflow,step}` | Attempts of a step that failed |
| `unop_run_exec_ms`, `unop_run_wait_ms` | Histograms: working time, and time that a run waited for a person |
| `unop_workspace_halted`, `unop_workspace_up` | The stop of a workspace, and a journal that cannot be read |
| `unop_active_remote_sessions` | Leases of remote computers |

The numbers come from the journal, thus a restart does not lose them. After `unop journal prune`, they are smaller. No number has a run ID, a variable, or an output.

An alert can start a workflow that repairs the run: let the program that sends the alert call a webhook, and give the workflow a user with the role `operator` of `unop-access`.
That user can steer, settle, resume, and fork a run. It cannot approve, roll back, or stop one.

## Webhooks

A workflow can declare its own webhook, in its file or in its `config.toml`:

```toml
[tool.unop.webhook]                  # in config.toml: [webhook]
enabled = true                       # the default is false
secret_ref = "env://DEPLOY_HOOK_SECRET"
name = "deploy"                      # optional. Default: the workflow name
```

The address is `POST /hooks/deploy`, or `POST /hooks/<workspace>/deploy` for a named workspace. A restart is not necessary.

- A person must accept each version: `unop check deploy/workflow.py --accept`. Until then, and after each change, the answer is status 409 with
  `NOT_ACCEPTED`. A rule in the operator policy is not sufficient for a webhook.
- `unop check` shows the address and the `secret_ref`, not the secret.
- A webhook in `daemon.toml` wins over a workflow file with the same name.
- Two accepted workflows with the same address: status 409, and nothing starts.

The operator can also give a webhook to a workflow that has no such table.

`~/.config/unop/daemon.toml`:

```toml
[webhooks.deploy]
path = "deploy/workflow.py"          # relative to --root
secret_ref = "env://DEPLOY_HOOK_SECRET"
```

`POST /hooks/deploy` with a JSON object. The workflow gets it as `ctx.vars["event"]`. Send two headers:

- `X-Unop-Timestamp`: Unix time in seconds. The limit is 5 minutes. A time before the first start of the daemon is refused.
- `X-Unop-Signature`: `sha256=` and the hexadecimal HMAC-SHA256 of `<timestamp>.<body>`.

A test from a terminal that has the secret:

```bash
BODY='{"disk": "sda"}'; T=$(date +%s)
SIG=$(printf '%s.%s' "$T" "$BODY" | openssl dgst -sha256 -hmac "$DEPLOY_HOOK_SECRET" | sed 's/^.* //')
curl http://127.0.0.1:7070/hooks/deploy -H "X-Unop-Timestamp: $T" -H "X-Unop-Signature: sha256=$SIG" -d "$BODY"
```

A delivery is accepted one time, also after a restart: `.runtime/webhooks.json` keeps the signatures for 5 minutes.

For a named workspace, use `[workspaces.<name>.webhooks.<hook>]` and the address `/hooks/<workspace>/<hook>`. Two workspaces cannot use the same
`secret_ref`.

## Change the page

`ui_dir` and `[ui.panels.<name>]` in `daemon.toml`: see `docs/ui-customization.md` in the source repository.

## Network

The daemon listens on `127.0.0.1`. The key `host` changes the listen address, and `allowed_hosts = ["unop.example.com"]` permits a name.
Without TLS, other persons on the network can then read the token. Use an SSH tunnel, a proxy with TLS, or TLS of the daemon:

```bash
unop-daemon --tls-cert server.pem --tls-key server.key
```

- `--tls-client-ca ca.pem` also asks each client for a certificate of that CA (mTLS). The token stays necessary.
- The key file must have mode 0600 and no password. A new certificate needs a restart.

## Several users

Optional. One token is the default. For users with roles, install `unop-access`: its README shows the table `[access]`.

When the daemon stops, it interrupts its active runs. `unop resume <run_id>` continues them.
