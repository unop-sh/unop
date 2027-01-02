# unop-cedar

`approval:cedar` decides approvals with [Cedar](https://www.cedarpolicy.com) policies in a local file. It needs no server.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-cedar"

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
cat > .config/unop/unop.cedar <<'EOF'
permit (principal, action == Action::"POST", resource == Connection::"tickets");
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
approval = "cedar"

[plugins.cedar]
policies = "~/.config/unop/unop.cedar"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run asks no policy. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```toml
# ~/.config/unop/policy.toml
approval = "cedar"

[plugins.cedar]
policies = "~/.config/unop/unop.cedar"
```

```cedar
permit (principal, action == Action::"POST", resource == Connection::"tickets")
when { context.target like "https://tickets.example.com/v1/notes*" && context.undo };

forbid (principal, action == Action::"DELETE", resource);
```

| Result of Cedar | Result in unop |
| --- | --- |
| A `permit` matches, and no `forbid` | The action is approved |
| A `forbid` matches | The action is denied |
| No policy matches, or a policy has an error | `unop` asks a person in the terminal |

If `cedar` is one of several approval drivers, for example in a gate of `unop-gates`, it never asks a person: it gives no vote, and the run waits.
Without a terminal, the run waits (exit code 75). A person then runs `unop resume RUN_ID` in a terminal and answers there. With this plugin,
`unop approve` and the buttons of the web pages cannot approve, because they would go around Cedar.

| Cedar | Value |
| --- | --- |
| `principal` | `Step::"<step>"` |
| `action` | `Action::"<operation>"`, for example `POST`, `SCALE`, or `CALL` for a tool |
| `resource` | `Connection::"<connection>"`. For a tool it is `Connection::"tool"` |
| `context` | `target`, `run_id`, `undo` and `secret` (Boolean), and `args` |

In `args`, a text, an integer, and a Boolean keep their type. A list, an object, a decimal number, and null are JSON text.

`entities` is an optional JSON file with Cedar entities, for example to put connections in groups. `unop` reads both files again for each question.
