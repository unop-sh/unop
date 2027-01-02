# Many servers

Each server has its own workspace, policy, journal, and approvals. The hub shows them on one page and sends actions. If the hub stops, each server
continues to work.

| Program | Where | Use |
| --- | --- | --- |
| `unop-daemon` | Each server | API, web page, and webhooks for one or more workspaces |
| `unop-hub` | One computer | One page for all servers |
| `unop-hub-node` | A server that the hub cannot reach | Calls the hub. It opens no port |
| `unop-remote` | A laptop | Looks at runs, approves, and rolls back, with a lease that you can end at once |
| `unop-graphql` | Each server | Read-only questions about the journal |
| `unop-site` | A build job | Static pages about the workflows |

## Direct, or outbound

| | Direct | Outbound |
| --- | --- | --- |
| Connection | The hub calls the server | The server calls the hub |
| Open port on the server | Yes, with TLS | None |
| Program on the server | `unop-daemon` | `unop-hub-node` |
| If the server is offline | An action fails immediately | An action waits, 5 minutes by default |

On the hub, `~/.config/unop/hub.toml`:

```toml
allowed_hosts = ["hub.example.com"]            # the name of the hub for outbound nodes

[nodes.prod-east]
url = "https://unop-east.example.com"
token_ref = "file:///etc/unop/prod-east.token"  # the daemon token of that server

[nodes.prod-west]
mode = "outbound"
token_ref = "file:///etc/unop/prod-west.token"  # a random text of 32 characters or more
```

```bash
unop-hub --port 7080
```

On `prod-west`, with the same token in a file:

```bash
unop-hub-node --hub https://hub.example.com --token-ref file:///etc/unop/hub.token --root /srv/workflows
```

The hub listens on `127.0.0.1` without TLS. For other computers, select one:

- A proxy with TLS in front of the hub. It must send only `/node/` from other computers.
- TLS in the hub: `unop-hub --tls-cert FILE --tls-key FILE`. `--tls-client-ca FILE` also demands a certificate from each client (mTLS).
  `unop-daemon` has the same options.

If the proxy is in a different container, set `host = "0.0.0.0"` in `hub.toml`, and let only the proxy reach the hub. `console_hosts` permits a name for
the page. Use a different name than for `/node/`, so that you can restrict it.

## More than one workspace on a server

```bash
unop-hub-node --hub https://hub.example.com --token-ref file:///etc/unop/hub.token --workspace noc=/srv/noc --workspace web=/srv/web
```

`unop-daemon` has the same option. Each workspace has its own journal and its own stop. On the hub, select a workspace on the page, or use
`/api/nodes/prod-west/workspaces/noc/...`.

## Accept a version on each server

The hub, the daemon, and the node cannot accept code. On each server, a person runs:

```bash
unop check deploy/workflow.py --accept
```

For many servers, write operator rules in `/etc/unop/policy.toml` instead, and send that file with your configuration tool. A workflow that the
rules cover needs no acceptance. Read [the security model](security-model.md) first: the rules then also permit later versions of the code.

## Sign-in for a team

The hub and the daemon start with one token. With the optional package `unop-access`, they have users with the roles `viewer`, `operator`, `approver`, and `admin`:

| Your situation | Use |
| --- | --- |
| A few persons or programs | `[users.<name>]` with a token for each one |
| An identity provider with OIDC | `[access.oidc]`: *Sign in with your organization*, and groups that become roles |
| A proxy that already signs people in | `[access.proxy]`: the proxy sends the name and the groups in headers. `networks` has its addresses |

The three can work together. The journal records the person: `oidc:ann@example.com (uid:501)`, and through a hub `admin/oidc:ann@example.com (uid:501)`. The configuration is in the
[README of unop-access](../plugins/unop-access/README.md).

The page shows who is signed in, and only the actions of that person. *Sign out* ends the session on the server: a copy of the cookie does not work after it.

For OIDC, the browser must reach the server with `https`. Put the name of the server in `allowed_hosts` (daemon) or `console_hosts` (hub).

## Connect a laptop, and end a session at once

With `unop-access` on the hub or on the daemon, a person connects a laptop:

```bash
unop-remote connect https://hub.example.com --label "ann laptop" --ttl 8h
```

The laptop gets a lease with an end. It does not keep the token of the person. Then `unop-remote status`, `runs`, `logs`, `approve`, and `rollback` work with the rights of that person.
With a hub, they work with the runs of each server. The hub needs the name in `console_hosts`.

| Situation | Who | Do this |
| --- | --- | --- |
| Work is finished | The person | `unop-remote disconnect` |
| A laptop is lost | The person, from a different computer | The tab *Sessions* on the page, or `unop-remote disconnect --all` |
| One session looks wrong | An admin | The tab *Sessions*, or `unop-remote revoke SESSION_ID` |
| A person leaves | An admin | Remove the person from `[users]` or at the identity provider. Then `unop-remote revoke-user NAME` |
| You do not know who has access | An admin | `unop-remote revoke-all`. The token of the server continues to work |

The next request of an ended session is refused. No restart is necessary. The end of a session does not stop its runs: use [Stop everything](#stop-everything) for that.

The hub and each daemon have separate lists. `revoke-all` on the hub does not end the sessions of a person who is signed in at a daemon directly.

## One workspace, several computers

A hub shows servers that work alone. If one server is not sufficient for the runs of one workspace, use [`unop-postgres`](../plugins/unop-postgres) instead: the journal is in Postgres,
and `unop-worker start` on each computer takes the next job.

| | Hub and nodes | Postgres and workers |
| --- | --- | --- |
| Journal | One SQLite file for each workspace | One schema in Postgres for each workspace |
| Who does a run | The server that got it | The first free worker |
| A server dies | Its runs wait for it | A different worker continues them after the lease |
| Needs | Nothing more | A Postgres server, and the same files on each computer |

Each computer needs its own acceptance of the workflow, or the same operator rules.

## Stop everything

`Stop everything on all servers` on the page, or:

```bash
curl -X POST http://127.0.0.1:7080/api/kill-all -H "Authorization: Bearer $(cat ~/.config/unop/hub.token)" -d '{}'
```

| Answer | Meaning |
| --- | --- |
| Status 200, `all_stopped: true` | Each server confirmed |
| Status 207 | At least one server did not confirm. `nodes` names it. `stopped: null`: the result is not known |

The stop reaches each workspace of each server. To stop one workspace, use `/api/nodes/<server>/workspaces/<name>/kill-all`.

A stop does not undo. A stopped workspace refuses new runs until a person permits them:

```bash
curl -X POST http://127.0.0.1:7080/api/nodes/prod-west/rearm -H "Authorization: Bearer $(cat ~/.config/unop/hub.token)" -d '{}'
```

If the hub is not available, use `unop kill --all` and `unop rearm` on the server, in the directory of the workspace.

## Questions about the runs

All servers, through the hub, with the last 500 runs of each:

```bash
unop-hub query --group-by node --state FAILED
```

One server, with the full journal:

```bash
unop-graphql --root /srv/workflows --query '{ summary { byState { key count } } runs(state: "FAILED", limit: 5) { runId workflow } }'
```

```bash
unop-hub sql "SELECT type, count(*) AS n FROM events GROUP BY type" --root /srv/workflows
```

All three only read.

## Pages for a review

```bash
unop-site build /srv/workflows --out ./site
```

The pages show the authority of each workflow, and no secret value. The build executes no workflow code. The build is the same for the same files and the same
operator policy, so you can keep it in Git and see each change of authority as a difference.

## Limits

- Without `unop-access`, one token opens all rights of the hub.
- `unop-hub sql` and `unop-graphql` read a SQLite journal only, not Postgres.
- The hub cannot show `unop-studio`. Open the daemon of that server.
- Actions that wait for an outbound node survive a restart of the hub. An action that was sent when the hub stopped is not sent again: look at the run.
- Tested with the proxy Caddy, a private certificate authority, and two nodes in separate Docker networks on one Linux computer. Not tested between
  computers or on the public internet.
