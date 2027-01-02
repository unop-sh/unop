# unop-graphql

Read-only GraphQL queries on the journal of one workspace, for reports and dashboards. It changes no run.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-graphql"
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
unop-graphql --query '{ summary { runs } }'
```

A dry run is not in the journal. The number grows after the first `unop run workflow.py`.

## Reference

```bash
unop-graphql --query '{ summary { runs byState { key count } byWorkflow { key count } } }'
unop-graphql --schema
```

How long, how many tokens, and which model:

```bash
unop-graphql --query '{ runs(limit: 5) { runId state error durationMs waitMs execMs inputTokens outputTokens reportedModel } }'
```

`durationMs` is `waitMs` (a person had to decide or to resume) plus `execMs` (the run worked).

Without `--query`, the program listens on `http://127.0.0.1:7090/graphql`. The token is in `~/.config/unop/graphql.token`.

```bash
curl http://127.0.0.1:7090/graphql -H "Authorization: Bearer $(cat ~/.config/unop/graphql.token)" \
  -d '{"query": "query($state: String) { runs(state: $state, limit: 5) { runId workflow attempts { step error } } }", "variables": {"state": "FAILED"}}'
```

| Query | Result |
| --- | --- |
| `runs(state, workflow, before, limit)`, `run(id)` | Runs, newest first, with `attempts`, `calls`, `approvals`, and `events` |
| `attempts`, `calls`, `approvals` | Rows of all runs, or of one `runId` |
| `events(runId, type, after, limit)` | Events, oldest first |
| `summary` | `runs`, `byState`, `byWorkflow`, and the sums and averages of time and tokens |

`--host` changes the listen address, and `--allowed-host NAME` permits the name of your TLS proxy. You can repeat it.

## Limits

- SQLite opens the journal with `mode=ro`. The schema has no mutation, and the program refuses `mutation` and `subscription`.
- One query: 10 levels, 500 fields, 200 rows in one list, 5000 rows, 5 seconds. Fragments and introspection count too. Thus the
  long introspection query of some tools is refused. Use `--schema`.
- Each request needs the bearer token and a `Host` of this computer or of `--allowed-host`. An `Origin` of a different page is refused.
- There is no TLS. For access from a different computer, use an SSH tunnel or a proxy with TLS.
- The journal is redacted when `unop` writes it. The program also redacts its token, and the value of each `env://` reference
  that is set in its environment. The answers contain the inputs and outputs of your workflows.

The parser and the executor are from [`graphql-core`](https://pypi.org/project/graphql-core/).
