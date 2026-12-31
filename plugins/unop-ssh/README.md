# unop-ssh

SSH connections for `unop`. The plugin uses the `ssh` program and has no other dependency.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-ssh"

[connections.web]
type = "ssh"
base_url = "ssh://ops@web-1.example.com"
methods = ["EXEC"]
paths = ["systemctl status nginx"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-ssh"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("status")
async def status(ctx: StepContext) -> str:
    reply = await ctx.request("web", "EXEC", "systemctl status nginx", irreversible=True)
    return str(reply.body["stdout"])
EOF
echo '{"EXEC *": {"body": {"exit_code": 0, "stdout": "active", "stderr": ""}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, write the user and the host of your server, then use `unop run workflow.py`.

## Reference

```toml
[connections.bastion]
type = "ssh"
base_url = "ssh://ops-bot@bastion.example.com:22"
methods = ["EXEC"]
paths = ["systemctl status *", "journalctl -u *"]
secret_ref = "file:///run/secrets/deploy_key"   # optional. Without it, ssh uses your agent and configuration
```

```python
reply = await ctx.request("bastion", "EXEC", "systemctl status nginx", irreversible=True)
print(reply.body["exit_code"], reply.body["stdout"])
```

- Each command is a mutation and asks for approval. An operator rule `gates = { EXEC = "allow" }` removes the question.
- Quotes, `;`, `|`, `&`, `$`, redirections, globs, and line breaks are refused. Put a complex command in a remote script.
- `stdout` and `stderr` have 1 MiB each at most. If the driver cut one, the body has `truncated = true`.
- The host key must be in `known_hosts`.
- `unop` never repeats a command with an unknown effect. The run stops in `NEEDS_OPERATOR`.
- `[plugins.ssh]` accepts `program` and `options`.
