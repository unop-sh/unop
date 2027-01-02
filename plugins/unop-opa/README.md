# unop-opa

`approval:opa` asks an [Open Policy Agent](https://www.openpolicyagent.org) server about each action that needs an approval.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-opa"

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
approval = "opa"

[plugins.opa]
url = "http://127.0.0.1:8181/v1/data/unop/decision"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run asks no server. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```toml
# ~/.config/unop/policy.toml
approval = "opa"

[plugins.opa]
url = "http://127.0.0.1:8181/v1/data/unop/decision"
```

```rego
package unop
import rego.v1

default decision := "ask"
decision := "allow" if { input.request.op == "SCALE"; input.request.args.replicas <= 3 }
decision := "deny" if { input.request.op == "DELETE" }
```

| Answer of the rule | Result |
| --- | --- |
| `"allow"` or `true` | The action is approved |
| `"deny"` or `false` | The action is denied |
| `"ask"`, no rule, an error, or another value | `unop` asks a person in the terminal |

If `opa` is one of several approval drivers, for example in a gate of `unop-gates`, it never asks a person: it gives no vote, and the run waits.
Without a terminal, the run waits (exit code 75). A person then runs `unop resume RUN_ID` in a terminal and answers there. With this plugin,
`unop approve` and the buttons of the web pages cannot approve, because they would go around OPA.

The input is `run_id`, `step_id`, `digest`, `undo`, `expires_at`, and `request` with `connection`, `op`, `target`, `args`, and `secret_ref`. It
contains no secret value.

Compare numbers with numbers. A value of `unop run --var amount=90` is the text `"90"`, and in Rego each text is more than each number: `"90" > 1000` is true. Convert the
value in the workflow with `int(...)`, or use `is_number` in the rule.

Keys: `url`, `token_env` (the name of the variable with the token), `timeout_s` (10), and `allow_insecure_http` for your own network.

## Also check the calls that need no approval

An approval driver sees only the actions with the gate `ask`. OPA cannot permit what the policy of `unop` denies. To let OPA refuse other calls, add a
hook. The input is then the JSON object of the hook. The hook refuses the call for `deny`, and also if OPA gives no answer.

```toml
[[hooks]]
on = "call.before"
command = ["python", "-m", "unop_opa"]
```
