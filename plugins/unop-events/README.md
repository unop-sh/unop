# unop-events

Send events of a run to an HTTP endpoint: ntfy, Slack, Discord, or your own service. It has no dependency other than `unop`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-events"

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
events = ["http"]

[plugins.http]
url = "https://ntfy.sh/my-topic"
format = "ntfy"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run sends no event. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```toml
events = ["http"]                          # in the workflow, workspace.toml, or the operator policy

[plugins.http]
url = "env://SLACK_WEBHOOK"                # an https address, or env://NAME or file:///path that has the address
format = "slack"                           # json (default), slack, discord, ntfy
events = ["approval.requested", "step.failed", "run.FAILED", "control.kill"]   # this is the default
secret_ref = "env://NTFY_TOKEN"            # optional. Sent as Authorization: Bearer
allow_private_network = false              # true for a service on your own network. In an operator file only
allow_insecure_http = false                # true: send the secret, or a url from env:// or file://, over http. In an operator file only
```

For ntfy, the address is `https://ntfy.sh/<topic>`.

`events` also accepts each event type of the journal, such as `run.SUCCEEDED`, and `*` patterns, such as `run.*`.

- The message has the workflow, the step, the run, the error, and the operation with its target. It does not have the arguments
  of a request, because a third party gets the message.
- `format = "json"` sends `{event, seq, run_id, workflow, step, approval, error, at, action}`. An event can arrive two times:
  use `run_id` and `seq`, or the header `Idempotency-Key`.
- The plugin uses the HTTP driver of the kernel: no redirect, no private address, and TLS for the original host name.
- A failure never changes the run. After two attempts, the sink stops for this command with a warning. The next `unop resume`
  of the run continues with the same event.
- Events go out only while a command owns the run. `unop kill` on a run without an owner sends its event at `unop resume`.
