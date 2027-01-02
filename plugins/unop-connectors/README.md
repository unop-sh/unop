# unop-connectors

Connection packs for 46 known products, model providers, and vector databases. Each one is a short TOML file: the address, the methods, the paths, the version header, and the name of the secret.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
packs = ["pack:github"]

[workflow]
name = "try-connectors"

[connections.issues]
use = "github"
methods = ["GET"]
paths = ["/repos/example/site/issues"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("titles")
async def titles(ctx: StepContext) -> list[str]:
    issues = (await ctx.request("issues", "GET", "/repos/example/site/issues")).body
    return [issue["title"] for issue in issues]
EOF
echo '{"GET *": {"body": [{"title": "Fix the login page"}]}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

The plan shows the pack, its digest, and each value that comes from it.

## Reference

```bash
uv add "unop-plugins[connectors]"
unop-connectors list
unop-connectors show github
unop-connectors init-pack github pagerduty --output packs/shared.toml
```

There are two ways to use a preset:

- `packs = ["pack:github"]` reads it from this package. A new version of the package can change it. `unop` then asks for a new acceptance, if your operator rules do not cover the
  workflow.
- `unop-connectors init-pack` copies presets into a file of your own, for all workflows of a workspace. `packs = ["../../packs/shared.toml"]` reads this file. It never replaces
  an existing file. To run a workflow with this file, this package is not necessary.

| Group | Presets |
| --- | --- |
| IT and DevOps | `servicenow`, `jira`, `linear`, `github`, `gitlab`, `pagerduty`, `datadog`, `cloudflare`, `zendesk` |
| Messages and documents | `slack`, `teams`, `discord`, `gmail`, `google-drive`, `google-sheets`, `google-calendar`, `ms-graph`, `notion`, `confluence`, `airtable` |
| Models | `deepseek`, `qwen-dashscope`, `moonshot-kimi`, `zhipu-glm`, `minimax`, `openrouter`, `groq`, `together`, `fireworks`, `ollama`, `vllm` |
| Vector databases | `qdrant`, `pinecone`, `weaviate`, `chroma`, `milvus` |
| Business and sign-in | `stripe`, `hubspot`, `salesforce`, `shopify`, `twilio`, `resend`, `sendgrid`, `quickbooks`, `xero`, `okta` |

### Models

One line in a workflow selects the provider for agent calls. It needs the package `unop-openai-compat`, and the key in the variable that the preset names:

```toml
runner = "openai-compat"
model = "deepseek-chat"

[plugins.openai-compat]
preset = "deepseek"
```

The same preset as a connection gives the other endpoints of the provider, such as embeddings and rerank. `unop docs openai-compat` has their arguments.

```toml
packs = ["pack:together"]

[connections.vectors]
use = "together"
paths = ["v1/embeddings"]
```

### Vector databases

A search and a change are both a `POST`, thus both ask. Give each one its own connection, with a path for one collection:

```toml
packs = ["pack:qdrant"]

[connections.kb_search]
use = "qdrant"
base_url = "https://qdrant.example.com:6333"
methods = ["POST"]
paths = ["/collections/public_kb/points/query"]

[connections.kb_write]
use = "qdrant"
base_url = "https://qdrant.example.com:6333"
methods = ["PUT", "POST"]
paths = ["/collections/public_kb/points", "/collections/public_kb/points/delete"]
```

The operator can then set `gates = { POST = "allow" }` for `kb_search` only. Pinecone, Milvus, and the GraphQL address of Weaviate have the name of the collection in the
body. A path cannot limit it there: use a key that can read one collection only. `unop-vector` is a store with rules for each collection, without a server.

### Change a preset for one workflow

```toml
packs = ["pack:notion", "pack:servicenow"]

[connections.notion]
use = "notion"
headers = { Notion-Version = "2025-09-03" }

[connections.tickets]
use = "servicenow"
base_url = "https://example.service-now.com"
secret_ref = "vault://secret/data/servicenow#auth"
methods = ["GET"]
```

- `headers` and `gates` merge. Each other key replaces the value of the preset. `unop docs packs` has all rules.
- `servicenow`, `jira`, `confluence`, `zendesk`, `salesforce`, `shopify`, `okta`, `qdrant`, `pinecone`, `weaviate`, and `milvus` have a `{placeholder}` in `base_url`, and `chroma` in `paths`. `unop check` refuses a request until you set your own address.
- `vault://` needs the package `unop-vault`.

### Before a real run

- A preset gives no authority. Your operator policy must permit the connection, its paths, and its headers.
- The methods and paths are a start, and wide for some products. Make them smaller: `/repos/OWNER/REPO/issues`, not `/repos/*`.
- `unop-connectors show NAME` says which secret the product wants. Some want a complete value, such as `Basic ...`, and not only a token. Never write the secret into a file.
- On 2026-12-29 we compared the address, the sign-in, and the version of each preset with public sources. For `salesforce`, `servicenow`, `quickbooks`, and `xero`, these were only
  search results. We did not compare each path, and we sent no signed-in request. Compare a preset with the documentation that it names.
- For the model and vector presets, we compared the address and the paths with the public documentation on 2026-12-30.
- `linear` and `shopify` have one address for all reads and changes. `unop` cannot see which one a request is.
- `datadog` uses an access token. The older pair of two keys is not possible with one connection.
