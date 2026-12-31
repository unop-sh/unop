# unop-hub

One console for several servers that run `unop-daemon`. Each server works fully without the hub.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-hub"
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
mkdir -p .config/unop
cat > .config/unop/hub.toml <<EOF
[nodes.local]
url = "http://127.0.0.1:7070"
token_ref = "file://$PWD/.config/unop/daemon.token"
EOF
unop check workflow.py
unop run workflow.py --dry-run
```

Then start a server and the hub on this computer. `HOME=$PWD` keeps your own settings as they are:

```bash
HOME=$PWD unop-daemon --root .
```

In a second terminal, in the same directory:

```bash
HOME=$PWD unop-hub
```

Open the address that the hub prints. The token is in the printed file.

## Reference

`~/.config/unop/hub.toml`:

```toml
[nodes.web-1]
url = "https://web-1.example.com"          # https is necessary, except for this computer
token_ref = "file:///run/secrets/web-1"    # or env://NAME. The token of the daemon on that server
```

```bash
unop-hub --port 7080
```

Open the address that it prints. Paste the token from `~/.config/unop/hub.token`. The page asks again after 7 days (`session_max_s`), or after *Sign out*.

The hub is a client of each daemon. Policy, acceptance, and approval stay on the server. The hub does not keep a node
token, does not follow a redirect, and does not copy a journal. A person with the hub token can do on all servers what the
API of each daemon permits. Protect the hub token accordingly.

## Servers that the hub cannot reach

A server behind a firewall or NAT can call the hub instead. It opens no port.

On the hub, in `hub.toml`:

```toml
allowed_hosts = ["hub.example.com"]        # the name of your TLS proxy. It opens the addresses /node/ only

[nodes.web-2]
mode = "outbound"
token_ref = "file:///etc/unop/web-2.token" # a random text of 32 characters or more, different for each node
command_ttl_s = 300                        # drop an action that waited longer. Default: 300
```

On the server, with the same token in a file:

```bash
unop-hub-node --hub https://hub.example.com --token-ref file:///etc/unop/hub.token --root /srv/workflows
```

`--root` needs the package `unop-daemon` but starts no daemon. Use `--daemon http://127.0.0.1:7070` if a daemon runs already.
A server on another computer needs TLS: a proxy or a tunnel in front of the hub, or TLS of the hub itself.

```bash
unop-hub --tls-cert server.pem --tls-key server.key
```

- `--tls-client-ca ca.pem` also asks each client for a certificate of that CA (mTLS). Tokens stay necessary.
- For a private CA, give `unop-hub-node` the option `--tls-ca`. For mTLS, also `--tls-cert` and `--tls-key`.
- For a daemon with TLS, set `tls_ca`, `tls_cert` and `tls_key` in its `[nodes.<name>]` table. They are file paths.
- `unop-hub query` finds a hub with TLS with `--hub https://127.0.0.1:7080 --tls-ca ca.pem`.

One token is the default. For users with roles, and for sessions that you can end at once, install the optional `unop-access`.
`unop-remote` of the package `unop-daemon` connects a laptop to the hub.

| Key in `hub.toml` | Use |
| --- | --- |
| `host`, or the option `--host` | The address to listen on. Default: `127.0.0.1`. A proxy in a different container needs `0.0.0.0` |
| `allowed_hosts` | Names of a proxy for `/node/` only |
| `console_hosts` | Names of a proxy for the page and the API |
| `ui_dir`, `[ui.panels.<name>]` | See `docs/ui-customization.md` in the source repository |
| `session_max_s` | The maximum life of a session in seconds. Default: 7 days |
| `metrics_token_ref` | A token for Prometheus. It opens only `GET /metrics` |
| `sql_root` | Permit the SQL drawer of the page to read the journal of this workspace. Default: off |


- `--workspace NAME=PATH` adds a named workspace. You can repeat it.
- The token of a node opens `/node/poll`, `/node/report` and `/node/result` for its own queue. It opens nothing else.
- The node does only the requests that the table below lists. Its policy, acceptance, and approvals stay in force.
- An action for an offline server waits in the queue. After `command_ttl_s` it is dropped, and the console shows the number.
- The hub gives each action to the node one time at most. If the connection breaks at that moment, the result is not known.
- `Stop everything` goes first and replaces older waiting actions.
- The waiting actions are in `~/.config/unop/hub_queue.db` (mode 0600), and survive a restart of the hub. The time limit continues during the stop.
  The file has the full text of each waiting action, not redacted, because the server needs it. The row is erased when the action leaves.

## Hubs below a hub

A hub can be a server of a different hub, for example one hub for each region:

```toml
[nodes.emea]
kind = "hub"
url = "https://hub.emea.example.com"
token_ref = "file:///run/secrets/hub-emea"   # the token of that hub
```

- The servers of `emea` get the names `emea.<server>`, on each level. There can be four levels.
- The page *Servers* shows the hubs as a map, with one cell for each server. Search and filter by region, health, role, and open approvals. Select a cell to open the server.
- An approval, a rollback, and each other action goes through the hub below. The journal of the server names the person who did it: `hub/alice`.
- The hub below keeps its own tokens, users, and queues. If it does not answer, only its servers are missing.

## Many clients at the same time

The hub has 128 places for browsers and programs. When all are used, a new request gets status 503 with `Retry-After`. Each outbound server has places of its own: clients cannot
push a server out.

## Studio

```toml
[ui.panels.studio]
title = "Studio"
actions = ["dry-run", "approve"]
```

With `unop-studio` installed on the hub, *Graph* at a workflow and *Show in Studio* at a run open the graph of that server. It is read-only: change a workflow on its server.
The daemon of that server also needs its own `[ui.panels.studio]`.

## Metrics

`GET /metrics` gives numbers in the text format of Prometheus: `unop_runs_total`, `unop_runs_waiting_approval`, `unop_runs_needs_operator`, `unop_step_failures_total`, `unop_run_exec_ms`, and
`unop_run_wait_ms` as in `unop-daemon`, with the server in each line, and:

| Name | Use |
| --- | --- |
| `unop_hub_nodes`, `unop_hub_nodes_online`, `unop_hub_node_up`, `unop_hub_node_halted` | The servers |
| `unop_hub_outbound_slots_used`, `unop_hub_queued_actions` | Connections and waiting actions of each outbound server |
| `unop_hub_client_slots_used`, `unop_hub_client_slots_limit`, `unop_hub_client_refused_total` | Places for clients, and requests that got status 503 |
| `unop_active_remote_sessions` | Leases of remote computers |

The hub counts from the lists of runs that it reads each 3 seconds. After a restart, it counts from the lists of that moment. The daemon has the exact numbers of its journal.

## Status

If a server does not answer, the hub shows the time of its last answer and its last known runs. The other servers continue.

## Workspaces

A server can have several workspaces. The page shows them, filters by them, and stops each one. `/api/nodes/<name>/workspaces/<workspace>/...` has the
same addresses as `/api/nodes/<name>/...`, which is for the default workspace. `POST /api/kill-all` stops each workspace of each server.

The page reads the hub again each 3 seconds.

## API

| Request | Result |
| --- | --- |
| `GET /api/nodes` | `[{name, url, reachable, error, last_answer, halted, workspaces: [{name, default, halted}], runs, approvals}]`. `halted`: at least one workspace is stopped |
| `GET /api/runs` | Runs of all servers, newest first. Each has `node` and `workspace` |
| `GET /api/approvals` | Open approvals of all servers |
| `GET /api/openapi.json` | OpenAPI 3.1: each address, parameter, and answer |
| `GET /api/nodes/<name>/runs/<id>`, `runs/<id>/events`, `workflows`, `workflows/plan?path=`, `connections`, `audit?limit=`, `status`, `plugins` | The answer of that server |
| `POST /api/nodes/<name>/` + `runs`, `runs/<id>/resume`, `settle`, `replay`, `rollback`, `kill`, `pause`, `steer`, `fork`, `approvals/<id>`, `kill-all`, `rearm` | The answer of that server. Status 502: no usable answer |
| `GET /api/sessions`, `POST /api/sessions`, `DELETE /api/sessions/<id>`, `POST /api/sessions/revoke-user/<name>`, `POST /api/sessions/revoke-all` | The sessions of this hub, as in `unop-daemon` |
| `POST /api/kill-all` | `{all_stopped, nodes: [{node, stopped, detail}]}`. Status 207: a server did not confirm. `stopped` is `null` if the result is not known |
| `GET /metrics` | Numbers for Prometheus. See above |
| `GET /api/query` | See below |
| `POST /api/sql` `{statement}` | `{rows}`. Status 403 without `sql_root`. Maximum: 1000 rows, 5 seconds, 8 MB |

`POST /api/nodes/<name>/runs` with `dry_run: true` sends nothing. The hub waits 30 seconds for the result. Update the nodes before the hub: an
older node does not know `dry_run` and starts a real run.

## Queries

```bash
unop-hub query --workflow triage --since 2026-12-01 --group-by day --duration
```

Filters: `node`, `workspace`, `workflow`, `state`, `step`, `since`, `until`. Groups: `node`, `workspace`, `workflow`, `state`, `step`, `day` (UTC). Each
row has `count` and `failures`. `--duration` adds the average and the maximum for ended runs, with the time that a run
waited for a person. `complete` is `false` if a server did not answer, or if it has more data than the hub can read: the
last 500 runs of a workspace, and 200 of them for steps. If a node is outbound, the command asks the hub that runs at `--port`.

For other questions, run one `SELECT` on a journal of this computer. It is read-only.

```bash
python -m unop_hub sql "SELECT type, count(*) AS n FROM events GROUP BY type" --root .
```
