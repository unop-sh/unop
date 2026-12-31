# Quickstart: one file, one real model

You make one file. It reads your notes, a model writes a summary, and the result goes to a file. Time: about 5 minutes.

You need [uv](https://docs.astral.sh/uv/) and a copy of this repository. In the repository, run:

```bash
uv sync --all-packages
```

```bash
source .venv/bin/activate
```

## 1. Try it without a model

```bash
mkdir -p ~/unop-demo && cd ~/unop-demo && unop init hello.py
```

```bash
unop run hello.py
```

`unop` shows the plan and asks if this version of the code can run. Read it, and answer `y`. The model in this file is a mock. It
costs nothing.

## 2. Write a useful file

Save this as `summary.py`:

```python
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-openai-compat"]
# [tool.unop]
# name = "summary"
# runner = "openai-compat"
# model = "openai/gpt-6-luna"
# ///
"""Read notes.txt, let a model make a short summary, and write it to outputs/."""
from pydantic import BaseModel
from unop import Workflow

wf = Workflow()


class Summary(BaseModel):
    title: str
    points: list[str]


@wf.step("summarize")
async def summarize(ctx) -> Summary:
    notes = ctx.read("notes.txt").decode()
    return await ctx.agent.run("Summarize these notes in at most 3 points.", context=[notes], output_type=Summary)


@wf.step("save")
async def save(ctx, summary: Summary) -> str:
    file = ctx.output_path("summary.md")
    file.write_text(f"# {summary.title}\n\n" + "\n".join(f"- {point}" for point in summary.points) + "\n", encoding="utf-8")
    return str(file)


@wf.main
async def main(ctx) -> str:
    return await save(ctx, await summarize(ctx))


if __name__ == "__main__":
    wf.cli()
```

```bash
echo "The printer on floor 2 is broken. Ana ordered a new one. It arrives on Friday." > notes.txt
```

## 3. Select a model

The file uses the plugin `openai-compat`. It works with each server that has the OpenAI chat format. Use one of these:

| Server | Address | Key | `model` in the file |
| --- | --- | --- | --- |
| [Ollama](https://ollama.com) on your computer | `http://127.0.0.1:11434/v1` | any text | the name that `ollama list` shows |
| [OpenRouter](https://openrouter.ai) | `https://openrouter.ai/api/v1` | your key | the ID on its model page |

```bash
export OPENAI_COMPAT_BASE_URL=https://openrouter.ai/api/v1
```

This command reads your key and does not show it:

```bash
read -rs "OPENAI_COMPAT_API_KEY?Key: " && export OPENAI_COMPAT_API_KEY
```

In `bash`, use `read -rsp "Key: " OPENAI_COMPAT_API_KEY && export OPENAI_COMPAT_API_KEY`. Never write a key in a workflow file.

## 4. Run it

```bash
unop check summary.py
```

```bash
unop run summary.py
```

The last lines show the `run_id` and the path of `summary.md`.

## 5. Look at what occurred

```bash
unop runs
```

```bash
unop logs RUN_ID
```

```bash
unop replay RUN_ID
```

`replay` shows the recorded result and calls no model.

## If it does not work

| Message | Do this |
| --- | --- |
| Exit code 77, `the workflow is not accepted` | Run the command that the message shows, in a terminal |
| Exit code 75, `WAITING_APPROVAL` | The run wants to change something. `unop approve ID`, then `unop resume RUN_ID` |
| Status 401 | The key is wrong or absent in this terminal |
| `the file raised ...` with a line number | The Python code has an error in that line |

Next: [work with documents and spreadsheets](non-it-guide.md), or [operations work](it-noc-cookbook.md). To let an AI assistant write
the file for you, [say one sentence](getting-started.md#say-one-sentence).
