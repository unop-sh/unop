# unop-anthropic

`runner:anthropic` runs a unop agent call with the Anthropic Messages API.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "anthropic"

[workflow]
name = "try-anthropic"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-anthropic"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("answer")
async def answer(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Say hello.", output_type=str))
EOF
echo '{"agent answer": {"output": "hello"}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set `ANTHROPIC_API_KEY`, then use `unop run workflow.py`.

## Reference

```toml
[tool.unop]
runner = "anthropic"
model = "claude-opus-5-6"
```

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

- Capabilities: strict outputs, no code mode, native resume.
- The default model is `claude-opus-5-6`. It needs 30-day data retention.
- The continuation is the message list and the token counts.
- The adapter does not enable a fallback model, because the journal pins the model. A refusal fails the step.
- `[plugins.anthropic]` changes the defaults: `model`, `max_tokens = 16000` for one reply, `max_turns = 20` for one agent call, and
  `timeout_s = 600` for one reply.
- A tool or an output type with free keys, such as `dict[str, int]`, is refused. The API returns such an object empty.
