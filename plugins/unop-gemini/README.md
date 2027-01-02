# unop-gemini

`runner:gemini` runs a unop agent call with Google Gemini. It uses the official SDK, `google-genai`, for the Gemini Developer API and for Vertex AI.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "gemini"
tools = ["close_ticket"]

[workflow]
name = "try-gemini"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-gemini"]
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

For a real run, set `GEMINI_API_KEY`, then use `unop run workflow.py`.

### Vertex AI

```toml
runner = "gemini"

[plugins.gemini]
vertexai = true
project = "my-project"
location = "global"
```

The SDK reads the default credentials of Google Cloud, for example from `gcloud auth application-default login`. No key is in a file.

## Tools that change something

- A tool with `risk="mutate"` never runs in the reply of the model. The step stops, and the operator answers for each call. The run then continues at the same place, also in a new process
  and after a restart.
- Only an explicit yes for this one call runs it. No answer, a no, a tool name that the workflow does not have, and two calls with the same ID run nothing.
- A reply that is not complete runs no tool: the step fails.

## Images and files

A `context` item that is one `data:` address is an attachment. Each other item is text.

| Context item | Gemini gets |
| --- | --- |
| `data:image/png;base64,...`, `data:audio/wav;base64,...`, `data:video/mp4;base64,...`, `data:application/pdf;base64,...` | The data itself, with its type |
| `data:text/uri-list,https://example.com/a.png` | The address. Google reads it |

```python
photo = (await ctx.request("files", "GET", "my-bucket/photo.png")).body
return await ctx.agent.run("What is broken?", context=[f"data:{photo['content_type']};base64,{photo['base64']}"], output_type=str)
```

## Reference

| Key in `[plugins.gemini]` | Default |
| --- | --- |
| `model` | `gemini-4-neon` |
| `vertexai` | `false`. `true` for Vertex AI |
| `project`, `location` | For Vertex AI. Without them, `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION` |
| `max_tokens` | 16000, for one reply |
| `max_turns` | 20, for one agent call |
| `timeout_s` | 600, for one reply |

- `model` at the top of `config.toml`, or `ctx.agent.run(model=...)`, wins over the table.
- Capabilities: strict outputs, no code mode, native resume.
- The adapter sends the thought signatures of the model back without a change.
- Tools together with a typed output need Gemini 3 or later.
- The automatic function calls of the SDK are off, and the adapter enables no tool that runs at Google.
- The journal keeps the messages, the token counts, and the name of the model that answered. It never has the key.
- The tests use the official SDK and a scripted server on the same computer, not the service itself.
