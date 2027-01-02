# unop-cohere

`runner:cohere` runs a unop agent call with the Command models, and gives citations. `connection:cohere` ranks and embeds texts. Both use the official SDK, `cohere`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "cohere"
tools = ["close_ticket"]

[workflow]
name = "try-cohere"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-cohere"]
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

For a real run, set `CO_API_KEY`, then use `unop run workflow.py`.

## An answer with its sources

`Cited` as the output type gives the answer, and the context item behind each part of it. The API makes the citations. They are not text of the model.

```python
from unop_cohere import Cited

answer = await ctx.agent.run("How long does a refund take?", context=["The sky is blue.", "A refund takes 5 days."], output_type=Cited)
for part in answer.citations:
    print(part.text, part.sources)      # 5 days ['2']
```

`sources` has the number of the context item, from 1. An answer without a source for an important part is a reason to ask a person.

## Rank and embed

```toml
[connections.cohere]
type = "cohere"
base_url = "https://api.cohere.com"
methods = ["RERANK", "EMBED"]
paths = ["rerank-v5.0-pro", "embed-v5.0-pro"]
secret_ref = "env://CO_API_KEY"
```

```python
ranked = await ctx.request("cohere", "RERANK", "rerank-v5.0-pro", query=question, documents=texts, top_n=3)
best = [row["text"] for row in ranked.body["results"]]

made = await ctx.request("cohere", "EMBED", "embed-v5.0-pro", texts=texts, input_type="search_document")
vectors = made.body["vectors"]
```

The path is the model, thus `paths` lists the permitted models. Both operations change nothing, and the default gate is `allow`. They send your texts to Cohere: the plan shows the address.
For a question, `input_type` is `search_query`. `RERANK` also takes `max_tokens_per_doc`, and `EMBED` takes `output_dimension`.

## Tools that change something

- A tool with `risk="mutate"` never runs in the reply of the model. The step stops, and the operator answers for each call. The run then continues at the same place, also in a new process
  and after a restart.
- Only an explicit yes for this one call runs it. No answer, a no, a tool name that the workflow does not have, and two calls with the same ID run nothing.
- A reply that is not complete runs no tool: the step fails.

## Images and files

A `context` item that is one `data:` address is an attachment. Each other item is text.

| Context item | The model gets |
| --- | --- |
| `data:image/png;base64,...` | An image, for a model that can see |
| `data:text/uri-list,https://example.com/a.png` | The address of an image. Cohere reads it |
| Each other `data:` type | Nothing. The step fails: change the file to text first |

```python
photo = (await ctx.request("files", "GET", "my-bucket/photo.png")).body
return await ctx.agent.run("What is broken?", context=[f"data:{photo['content_type']};base64,{photo['base64']}"], output_type=str)
```

## Reference

| Key in `[plugins.cohere]` | Default |
| --- | --- |
| `model` | `command-a-plus-05-2026` |
| `base_url` | `https://api.cohere.com`, or your private deployment |
| `max_tokens` | 16000, for one reply |
| `max_turns` | 20, for one agent call |
| `timeout_s` | 600, for one reply |

- `model` at the top of `config.toml`, or `ctx.agent.run(model=...)`, wins over the table.
- Capabilities: strict outputs, no code mode, native resume.
- The API does not take a response format together with tools. Then the model gives its typed answer through one more tool, `final_answer`.
- A tool or an output type with free keys, such as `dict[str, int]`, is refused.
- The journal keeps the messages, the token counts, and the name of the model that you asked for, because the API does not report one. It never has the key.
- The tests use the official SDK and a scripted server on the same computer, not the service itself.
