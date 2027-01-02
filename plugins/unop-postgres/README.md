# unop-postgres

Optional. The journal of `unop` in Postgres, and `unop-worker`: a pool of workers on one or more computers. Without this package, the journal is SQLite in
`.runtime/`, and that needs no setup. Use Postgres only if several computers must do the runs of one workspace.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-postgres"

[connections.tickets]
base_url = "https://tickets.example.com"
methods = ["POST"]
paths = ["/notes"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("note")
async def note(ctx: StepContext) -> str:
    reply = await ctx.request("tickets", "POST", "/notes", json={"text": "hello"}, irreversible=True)
    return str(reply.body["id"])
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
storage = "postgres"

[plugins.postgres]
dsn_ref = "env://UNOP_POSTGRES"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run needs no database. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```bash
uv pip install "unop-plugins[postgres]"
```

```toml
# ~/.config/unop/policy.toml, or /etc/unop/policy.toml. A workflow cannot select the storage
storage = "postgres"

[plugins.postgres]
dsn_ref = "env://UNOP_POSTGRES"   # or file:///path. For example postgresql://user:password@db.example.com/unop?sslmode=verify-full
schema = "tickets"                # optional. Default: unop_<name of the workspace directory>
```

The first command makes the schema and its tables. The user of the database needs `CREATE` for that one time.

## Workers

```bash
unop-worker add flow.py --vars '{"id": 7}'     # prints the run ID
```

```bash
unop-worker start --slots 4 --lease 30         # on each computer
```

```bash
unop-worker list
```

- One worker gets a job (`SELECT ... FOR UPDATE SKIP LOCKED`). It renews its lease while the run works.
- If a worker dies, its lease ends. A different worker continues the run with `unop resume`. Steps that are complete do not run again.
- If a run needs an approval, the job waits and uses no worker. After `unop approve`, a worker continues the run.
- `unop kill --all` stops the runs of all computers, and no worker starts a job until `unop rearm`.
- A job that stops its worker 5 times gets the state `CRASHED`, and no worker takes it again.
- A job with the state `REFUSED` did not start. `unop-worker list` says why. For example, the operator of that computer did not accept the workflow.

## What each computer needs

- The same files at the same path. The simplest way is one container image.
- The same operator policy, the same accepted workflows, and the same secrets.
- A correct clock. The end of an approval uses the clock of the computer.
- A direct connection to Postgres, or a pooler in session mode. A pooler in transaction mode loses the lock of a run.

## What it promises

The rules are those of the SQLite journal, because it is the same code with a different connection. Each change of a state is one transaction with one event. A
write needs the current epoch of the run, thus a worker that lost its run cannot write. The events have the same hash chain (`unop verify-log`), and the
database refuses a change of them. A mutation goes to `DISPATCHED` in the journal before the first byte is sent. After a crash in that moment, `unop` does what
it does with SQLite: it sends the same idempotency key again only if the driver permits that, or it asks a person.

The database stores the same redacted text as SQLite. The variables of a job are stored as you give them: do not put a secret in `--vars`.

## Limits

- `unop-graphql` and the SQL page of `unop-hub` read the SQLite file only.
- The files in `outputs/` and the position of each event sink stay on the computer that did the run. After a change of the computer, a sink can get events a
  second time.
- Two workspaces with the same directory name share one schema. Set `schema`, or give them different names.
- An existing SQLite journal is not copied.

## Tests

`uv run pytest plugins/unop-postgres/tests` needs no database. With `UNOP_TEST_POSTGRES_DSN=<address>` it also does the crash tests of the core on that database: a
`SIGKILL` before and after each transition, then recovery. Each test makes a schema and removes it.
