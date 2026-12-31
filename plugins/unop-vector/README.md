# unop-vector

`connection:vector` stores texts with their vectors, and searches them by meaning. A rule permits or refuses each collection.
The default store is one SQLite file, without a server. PostgreSQL with pgvector is optional.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-vector"

[connections.kb]
type = "vector"
base_url = "sqlite://local"
methods = ["SEARCH", "UPSERT", "DELETE"]
paths = ["collection/public_kb"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-vector"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("put_back")
async def put_back(ctx: StepContext, data: dict) -> None:
    if data["delete"]:
        await ctx.request("kb", "DELETE", "collection/public_kb", **data["delete"])
    if data["upsert"]:
        await ctx.request("kb", "UPSERT", "collection/public_kb", **data["upsert"])


@wf.step("learn")
async def learn(ctx: StepContext) -> int:
    items = [{"id": "vpn", "text": "Restart the VPN client.", "metadata": {"source": "handbook.md"}}]
    reply = await ctx.request("kb", "UPSERT", "collection/public_kb", items=items, vectors=[[0.1, 0.9, 0.2]], undo="put_back")
    ctx.record_undo(reply.call_id, reply.body["undo"])
    return reply.body["count"]


@wf.step("find")
async def find(ctx: StepContext) -> str:
    found = await ctx.request("kb", "SEARCH", "collection/public_kb", vector=[0.1, 0.8, 0.3], limit=1)
    return found.body["matches"][0]["text"]
EOF
cat > fixtures.json <<'EOF'
{"UPSERT *": {"body": {"count": 1, "undo": {"delete": {"ids": ["vpn"]}, "upsert": null}}}, "SEARCH *": {"body": {"matches": [{"text": "Restart the VPN client."}]}}}
EOF
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, use `unop run workflow.py`. It needs no server and no key: the three numbers are the vectors. A real workflow gets them from an embeddings model.

## Operations

The path is `collection/NAME`. A name has `a-z`, `0-9`, `_`, and `-`.

| Operation | Default gate | Arguments | `body` of the answer |
| --- | --- | --- | --- |
| `SEARCH` | allow | `vector`. Also `limit` (1 to 100, default 10), `filter`, `min_score`, `model` | `matches`, `compared`, `query_sha256`, `model`, `dimensions`, `revision` |
| `LIST_COLLECTIONS` | allow | None. The name in the path can have `*` | `collections`: `name`, `dimensions`, `model`, `items`, `revision` |
| `UPSERT` | ask | `items` and `vectors` in the same order. Also `model` | `count`, `revision`, `undo` |
| `DELETE` | ask | `ids` | `count`, `undo` |

- An item has `id`, and can have `text` and `metadata` with any JSON. `UPSERT` replaces an item with the same `id`.
- Vectors of each model and length work, up to 16,000 numbers. A vector is a list, or the base64 text that an embeddings endpoint gives with `encoding_format = "base64"`.
- The first `UPSERT` fixes the length and the `model` of a collection. A vector of a different length or model is refused: its score has no meaning.
- `filter` compares metadata keys with one value each: `filter={"team": "ops"}`. The score is the cosine similarity, from -1 to 1.
- `undo` has the arguments for `DELETE` and `UPSERT` that put the earlier items back. A part that is not necessary is `null`.

## Who can read and write what

```toml
[connections.kb]
type = "vector"
base_url = "sqlite://local"
methods = ["SEARCH", "LIST_COLLECTIONS"]
paths = ["collection/public_*"]             # collection/hr_payroll is refused before the search
```

- `LIST_COLLECTIONS` shows only names that the path permits: with this rule, `collection/public_*` works and `collection/*` is refused.
- A text in the store can come from a stranger, and a model can follow its instructions. Keep the gate of `UPSERT` at `ask`. The approval shows the texts before the numbers.
- The rules apply to workflows. A person who can read the SQLite file can read all collections. Use one file for each group of people, or PostgreSQL.

## Where an answer comes from

Each match has the `id`, the `sha256` of its text, the `revision` of the collection that wrote it, the time, and `written_by`: the key of the `UPSERT` call in the journal.
The journal keeps the complete answer of a search. Thus `unop replay RUN` shows which texts a run used, also after the collection changed.

## Settings

```toml
[plugins.vector]
path = ".runtime/vectors.db"                # the SQLite file, from the directory where the command starts
database = "knowledge"                      # PostgreSQL only
ca_file = "~/ca.pem"                        # PostgreSQL only: a private CA
tls = "off"                                 # PostgreSQL only: for a private network. In an operator file only. Default: verify, except on this computer
```

For PostgreSQL, install `unop-vector[pgvector]`, and do `CREATE EXTENSION vector` one time as administrator. Then:

```toml
[connections.kb]
type = "vector"
base_url = "postgres://unop@db.example.com:5432"
methods = ["SEARCH", "UPSERT", "DELETE"]
paths = ["collection/public_kb"]
secret_ref = "env://KB_PASSWORD"
```

- SQLite compares each vector of the collection: 10,000 vectors with 384 numbers need less than one second. For more than about 50,000 vectors, use PostgreSQL with an index of your own.
- pgvector keeps float32 numbers. SQLite keeps the numbers as you send them.
- Qdrant, Pinecone, Weaviate, Chroma, and Milvus have connection packs in `unop-connectors`. They need no plugin.
