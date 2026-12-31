# unop-openai-compat

`runner:openai-compat` runs a unop agent call on an OpenAI-compatible `/chat/completions` endpoint: DeepSeek, Ollama,
OpenRouter, or vLLM. `connection:model-api` sends requests to the other endpoints: decisions, embeddings, rerank, responses, images, and audio.
Both use the standard library only.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "openai-compat"

[workflow]
name = "try-openai-compat"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-openai-compat"]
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

For a real run, start Ollama, add `model = "<model name>"` to `config.toml`, then use `unop run workflow.py`.

## Select a provider in one line

With the package `unop-connectors`, `preset` gives the address and the name of the variable for the key:

```toml
runner = "openai-compat"
model = "deepseek-chat"

[plugins.openai-compat]
preset = "deepseek"       # or qwen-dashscope, moonshot-kimi, zhipu-glm, minimax, openrouter, groq, together, fireworks, ollama, vllm
```

## Images, PDF files, and sound

A `context` item that is one `data:` address is an attachment. Each other item is text.

```python
photo = (await ctx.request("files", "GET", "my-bucket/photo.png")).body
return await ctx.agent.run("What is broken?", context=[f"data:{photo['content_type']};base64,{photo['base64']}"], output_type=str)
```

| Context item | The model gets |
| --- | --- |
| `data:image/png;base64,...` | An image. `image_url` in the format of the endpoint |
| `data:text/uri-list,https://example.com/a.png` | An image that the server of the model reads itself |
| `data:audio/wav;base64,...` | A sound. `input_audio` with the format `wav`, `mp3`, or the name after `audio/` |
| `data:application/pdf;name=report.pdf;base64,...` | A file. Each other type is also a file |
| `data:video/mp4;base64,...` | A video. `video_url`, which vLLM and Qwen use |

The model must support the type. An unknown type gives the error of the server.

## The other endpoints

```toml
[connections.models]
type = "model-api"
base_url = "https://api.openai.com"
methods = ["POST"]
paths = ["v1/decisions", "v1/embeddings"]
secret_ref = "env://OPENAI_API_KEY"
```

```python
question = {"type": "choice", "name": "team", "instructions": "Which team?", "choices": [{"value": "billing"}, {"value": "support"}]}
reply = await ctx.request("models", "POST", "v1/decisions", model="gpt-6-luna", input=ticket, questions=[question])
answer = reply.body["answers"][0]
team = answer["choice"] if answer["type"] == "choice" and answer["confidence"] > 0.8 else "person"
```

| The path ends with | Needs `model` and | The plugin checks the answer |
| --- | --- | --- |
| `decisions` | `input`, `questions` | One answer for each question, of its type. The choice is one of the choices. Probabilities are 0 to 1. An answer can also have the type `refusal` |
| `embeddings` | `input` | One vector for each input, in the order of the input, all with the same length and only numbers |
| `rerank` | `query`, `documents` | Each result names a document. The best one is first |
| `responses` | `input` | |
| `images/generations` | `prompt` | |
| `audio/transcriptions` | `file`: an object with `base64`, `name`, and an optional `content_type` | |
| `audio/speech` | `input`, `voice` | The body is `content_type`, `size`, and `base64` |
| `chat/completions` | `messages` | |

- The arguments of the request are the JSON body of the endpoint. Each field that the server knows works.
- An answer of a model changes nothing, thus the default gate is `allow`. A request with a hosted tool, such as a remote MCP server, asks: the server runs that tool itself.
- A wrong answer fails the step. It never gives a wrong route or a wrong vector to the workflow.
- `stream` and `background` are refused. One request waits `request_timeout_s` of `[limits]`, 30 seconds by default.
- Not each server has each endpoint. OpenRouter has decisions with a different format, which this plugin refuses.

| Key in `[plugins.model-api]` | Default |
| --- | --- |
| `secret_header` | `Authorization`, as a Bearer token. Azure: `api-key` |
| `max_bytes` | 33554432, for the request and for the answer |
| `allow_private_network` | `false`. `true` for a server on this computer or your network, such as Ollama. In an operator file only |
| `allow_insecure_http` | `false`. `true` sends the key over `http` to a different computer. In an operator file only |

## Reference

```toml
[tool.unop]
runner = "openai-compat"
model = "<model name>"
```

| Variable | Value |
| --- | --- |
| `OPENAI_COMPAT_BASE_URL` | URL before `/chat/completions`. Default: `http://127.0.0.1:11434/v1` (Ollama) |
| `OPENAI_COMPAT_API_KEY` | Optional. It needs an `https` URL or a loopback address |

| Key in `[plugins.openai-compat]` | Default |
| --- | --- |
| `preset` | None. The name of a connection pack. `base_url` and `api_key_env` are then only for a different region or key |
| `base_url` | `OPENAI_COMPAT_BASE_URL` |
| `api_key_env` | The name of the variable that contains the key. With `base_url`, no key goes out if this name is absent |
| `headers` | More headers. The value `env://NAME` is a secret from the variable `NAME` |
| `retries` | 2 more requests after status 429 or 503. The wait is `Retry-After`, or 1 and 2 seconds. Above 60 seconds, the call fails |
| `model` | None. It is used if the workflow has no model |
| `max_turns`, `timeout_s` | 20 turns for one agent call, 300 seconds for one reply |
| `max_tokens` | The default of the server |
| `allow_insecure_http` | `false`. `true` sends the key over `http`, for a private network. In an operator file only |

- Capabilities: best-effort outputs, no code mode, native resume after an approval.
- The prompt contains the output schema. The kernel validates the output.
- After an approval, the adapter continues the stored conversation. It does not ask the first question again.
- More reliable: let the model return a typed output, and do the mutation with `ctx.request` in a later step. A
  completed step does not run again.

## Examples

OpenRouter:

```toml
[plugins.openai-compat]
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"
headers = { HTTP-Referer = "https://example.com", X-Title = "ops" }
```

Azure:

```toml
[plugins.openai-compat]
base_url = "https://my-resource.openai.azure.com/openai/v1"
headers = { api-key = "env://AZURE_OPENAI_API_KEY" }
```
