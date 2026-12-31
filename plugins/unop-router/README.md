# unop-router

`runner:router` asks the first route. It asks the next route if the first one fails, gives a wrong output, or is not sure.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "router"

[workflow]
name = "try-router"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("answer")
async def answer(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Say hello.", output_type=str))
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
[[plugins.router.routes]]
runner = "openai-compat"
model = "my-local-model"
settings = { base_url = "http://127.0.0.1:11434/v1" }
EOF
echo '{"agent answer": {"output": "hello"}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```toml
# ~/.config/unop/policy.toml
[plugins.router]
daily_usd = 5.0
min_confidence = 0.7

[[plugins.router.routes]]
runner = "openai-compat"
model = "<local model>"
settings = { base_url = "http://127.0.0.1:11434/v1" }

[[plugins.router.routes]]
runner = "anthropic"
model = "<model>"
input_usd = 4.0
output_usd = 20.0
max_usd = 0.50
```

The workflow has `runner = "router"`.

| Key | Meaning |
| --- | --- |
| `routes` | The runners in order. `settings` is the table of this runner. `[plugins.<runner>]` does not apply |
| `input_usd`, `output_usd` | The price of a million tokens. You set the prices: the router knows none |
| `max_usd` | The most that one agent call can cost on this route. With `daily_usd`, a route with a price needs it |
| `daily_usd` | The limit for one UTC day, for all workflows of this user. Without it, there is no limit |
| `min_confidence`, `confidence_field` | An output with a number below the minimum in this field goes to the next route. Default field: `confidence` |
| `ledger` | The file with the money of the day. Default: `~/.config/unop/router/spend.json` |

## Rules

- The next route starts after an error, an output that does not match the type, or a low confidence. The answer of the last route is final.
- After a tool changed something, no other route starts. The step fails, and unop undoes it.
- A refusal by policy or by a person is not a failure of the model. No other route starts.
- A paid call reserves `max_usd` before it starts, and pays its real price when it ends. Runs at the same time cannot pass the limit together. If the
  call fails, the tokens are unknown, and the reservation stays until the next day.
- The limit is as good as `max_usd`. Set `max_tokens` and `max_turns` in `settings` so that one call cannot cost more.
- The model of the workflow, if it has one, selects the first route.
- Each route needs a runner that can continue after an approval: `anthropic`, `openai`, and `openai-compat` can.
