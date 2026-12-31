# unop-mistral

`runner:mistral` runs a unop agent call with the models of Mistral AI. It uses the official SDK, `mistralai`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "mistral"
tools = ["close_ticket"]

[workflow]
name = "try-mistral"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-mistral"]
# ///
from pydantic import BaseModel
from unop import StepContext, Workflow


class Triage(BaseModel):
    team: str
    severity: int


wf = Workflow()


@wf.undo("reopen_ticket")
async def reopen_ticket(ctx: StepContext, data: dict[str, str]) -> None:
    print("open again:", data["ticket"])


@wf.tool(risk="mutate", undo="reopen_ticket")
async def close_ticket(ctx: StepContext, ticket: str) -> dict[str, str]:
    """Close one ticket. Each call asks the operator."""
    return {"ticket": ticket}


@wf.step("triage")
async def triage(ctx: StepContext) -> Triage:
    ticket = "Ticket 7: the card was charged two times."
    return await ctx.agent.run("Which team owns this? Severity is 1 to 5.", context=[ticket], output_type=Triage, tools=["close_ticket"])
EOF
echo '{"agent triage": {"output": {"team": "billing", "severity": 3}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set `MISTRAL_API_KEY`, then use `unop run workflow.py`.

## Tools that change something

- A tool with `risk="mutate"` never runs in the reply of the model. The step stops, and the operator answers for each call. The run then continues at the same place, also in a new process
  and after a restart.
- Only an explicit yes for this one call runs it. No answer, a no, a tool name that the workflow does not have, and two calls with the same ID run nothing.
- A reply that is not complete runs no tool: the step fails.

## Images and files

A `context` item that is one `data:` address is an attachment. Each other item is text.

| Context item | The model gets |
| --- | --- |
| `data:image/png;base64,...` | An image |
| `data:audio/wav;base64,...` | A sound, for a model that can hear |
| `data:application/pdf;name=report.pdf;base64,...` | A document with this name. Each other type is also a document |
| `data:text/uri-list,https://example.com/a.png` | The address of an image. Mistral reads it |

```python
photo = (await ctx.request("files", "GET", "my-bucket/photo.png")).body
return await ctx.agent.run("What is broken?", context=[f"data:{photo['content_type']};base64,{photo['base64']}"], output_type=str)
```

## Reference

| Key in `[plugins.mistral]` | Default |
| --- | --- |
| `model` | `mistral-large-latest`. This name moves to new versions: for a fixed one, use its full name |
| `server_url` | `https://api.mistral.ai` |
| `max_tokens` | 16000, for one reply |
| `max_turns` | 20, for one agent call |
| `timeout_s` | 600, for one reply |

- `model` at the top of `config.toml`, or `ctx.agent.run(model=...)`, wins over the table.
- Capabilities: strict outputs, no code mode, native resume.
- A tool or an output type with free keys, such as `dict[str, int]`, is refused: a strict schema has no form for it.
- The journal keeps the messages, the token counts, and the name of the model that answered. It never has the key.
- The tests use the official SDK and a scripted server on the same computer, not the service itself.
