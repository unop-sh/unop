# unop-vault

Read secrets from HashiCorp Vault, KV version 2. It has no dependency other than `unop`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-vault"

[connections.tickets]
base_url = "https://tickets.example.com"
methods = ["GET"]
paths = ["/v1/notes"]
secret_ref = "vault://secret/data/tickets#token"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-vault"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("read")
async def read(ctx: StepContext) -> list:
    return list((await ctx.request("tickets", "GET", "/v1/notes")).body)
EOF
echo '{"GET *": {"body": [{"id": 7}]}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run reads no secret. For a real run, set `VAULT_ADDR` and `VAULT_TOKEN`.

## Reference

```toml
[connections.tickets]
base_url = "https://tickets.example.com"
methods = ["GET", "POST"]
paths = ["/v1/*"]
secret_ref = "vault://secret/data/tickets#token"     # vault://<mount>/data/<path>#<field>

```

```toml
# ~/.config/unop/policy.toml. A workflow cannot set this key
[plugins.vault]                                      # optional
allow_private_network = true                         # for a Vault on your own network
```

```bash
export VAULT_ADDR=https://vault.example.com:8200 VAULT_TOKEN=...
```

- The plugin reads the newest version one time for each command. The value goes to the connection only. The journal has the
  reference, and the kernel removes the value from all texts.
- `VAULT_ADDR` and `VAULT_TOKEN` come from the environment only. A workflow cannot send the token to a different server.
- `VAULT_ADDR` must be `https`, or `http` on this computer. For a private container or mesh network, `allow_insecure_http = true` permits
  `http`. Then each program on that network path can read the token. It counts in an operator file only. The plugin does not follow a redirect.
- For a namespace of Vault Enterprise, put it before the mount: `vault://team-a/secret/data/tickets#token`.
- An error has the reference and the status. It never has the token or the answer of Vault.

**Limits:** the plugin does not log in and does not renew a token. `unop steer` does not know Vault values before the run reads
them, so do not paste such a value in a directive.
