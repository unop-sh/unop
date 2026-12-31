# unop-openai

`runner:openai` runs a unop agent call with the OpenAI Agents SDK.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "openai"

[workflow]
name = "try-openai"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-openai"]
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

For a real run, set `OPENAI_API_KEY`, then use `unop run workflow.py`.

## Reference

```toml
[tool.unop]
runner = "openai"
model = "<model name>"
```

Set `OPENAI_API_KEY` in the environment. Without a `model` key, the adapter uses the default model of the SDK.

- Capabilities: strict outputs, code mode, native resume.
- Code mode is off. `Workflow(runner=OpenAIRunner(code_mode=True))` permits generated programs to call read-only tools. A mutating tool always has `allowed_callers=["direct"]`.
- The adapter turns off SDK tracing and runs one tool at a time.
- The continuation is the `RunState` of the SDK as plain text. It has no application context.
- A tool or an output type must permit a strict schema: use models with named fields.
