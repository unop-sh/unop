# unop-sql

`connection:postgres` and `connection:mysql`. A query runs in a read-only transaction. A change is one statement in one transaction.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-sql"

[connections.shop]
type = "postgres"
base_url = "postgres://app@db.example.com"
methods = ["QUERY"]
paths = ["shop"]
secret_ref = "env://DB_PASSWORD"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-sql"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("orders")
async def orders(ctx: StepContext) -> list:
    reply = await ctx.request("shop", "QUERY", "shop", sql="SELECT id FROM orders WHERE state = %s", params=["open"])
    return list(reply.body["rows"])
EOF
echo '{"QUERY *": {"body": {"rows": [{"id": 7}], "row_count": 1}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For MySQL, use `mysql` and `mysql://`. For a real run, set `DB_PASSWORD`, then use `unop run workflow.py`.

## Reference

```toml
# ~/.config/unop/policy.toml
[connections.tickets]
type = "postgres"
base_url = "postgres://app@db.example.com:5432"
methods = ["QUERY", "EXECUTE"]
paths = ["ops/state", "ops/close"]
secret_ref = "env://DB_PASSWORD"

[plugins.postgres.statements]
state = "SELECT state FROM tickets WHERE id = %s"
close = "UPDATE tickets SET state = 'closed' WHERE id = %s"
```

```python
reply = await ctx.request("tickets", "QUERY", "ops/state", params=[7])
state = reply.body["rows"][0]["state"]
```

| Path | Statement |
| --- | --- |
| `DATABASE/NAME` | Only the text `NAME` of the operator. The workflow gives `params` |
| `DATABASE` | The text in `sql`. Permit this path only if each statement can run, because a rule cannot limit the text |

## Change and undo

```python
await ctx.request("tickets", "EXECUTE", "ops", undo="reopen", sql="UPDATE tickets SET state = 'closed' WHERE id = %s", params=[7],
                  before="SELECT id, state FROM tickets WHERE id = %s", expect_rows=1)
```

- `before` is a query in the same transaction. Its rows are in `data["before"]` of the undo handler. `before_params` is optional: the default is `params`.
- `expect_rows`: if the statement changes another number of rows, the transaction rolls back.
- An error before the commit changes nothing. If the connection stops at the commit, the effect is unknown, and the run waits for the operator.
- Values go in `params`, never in the text.

## Limits

- 1000 rows and 8 MiB of JSON for each result. Decimal numbers and times are text, and also `NaN` and `Infinity`.
- `mysql` permits only `INSERT`, `UPDATE`, `DELETE`, `REPLACE`, and `WITH` in `EXECUTE`: MySQL cannot roll back `CREATE` or `DROP`. A table must use
  InnoDB.
- A read-only transaction cannot stop a function that acts outside the database. Use a database user with only the rights that you need.
- TLS with a verified certificate is the default for a host that is not loopback. `ca_file` is your own CA. `tls = "off"` is for a private network, and
  counts in an operator file only. Put these keys in `[plugins.postgres]` or `[plugins.mysql]`.
- Tested with PostgreSQL 16 and MariaDB 11.
