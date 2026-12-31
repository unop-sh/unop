# unop-s3

`connection:s3` reads and writes files in S3-compatible object storage: AWS S3, Cloudflare R2, MinIO, Google Cloud Storage, and Ceph.
It signs each request with AWS Signature Version 4 from the standard library. It needs no vendor SDK.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-s3"

[connections.files]
type = "s3"
base_url = "https://s3.eu-central-1.amazonaws.com"
methods = ["GET", "PUT", "DELETE"]
paths = ["my-bucket/reports/*"]
secret_ref = "env://S3_KEYS"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-s3"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("remove_copy")
async def remove_copy(ctx: StepContext, data: dict) -> None:
    await ctx.request("files", "DELETE", data["path"])


@wf.step("copy")
async def copy(ctx: StepContext) -> str:
    report = (await ctx.request("files", "GET", "my-bucket/reports/today.pdf")).body
    path = "my-bucket/reports/archive/today.pdf"
    saved = await ctx.request("files", "PUT", path, base64=report["base64"], content_type=report["content_type"], create_only=True, undo="remove_copy")
    ctx.record_undo(saved.call_id, {"path": path})
    return report["sha256"]
EOF
cat > fixtures.json <<'EOF'
{"GET *": {"body": {"base64": "JVBERi0xLjc=", "content_type": "application/pdf", "sha256": "8a1c"}}, "PUT *": {"body": {"etag": "1"}}}
EOF
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set your own `base_url` and `paths`, and put `ACCESS_KEY:SECRET_KEY` into the variable `S3_KEYS`. Then use `unop run workflow.py`.

## Operations

The path is `BUCKET/KEY` with the key as plain text: write a space as a space. Thus `paths = ["my-bucket/reports/*"]` permits one prefix of one bucket.

| Operation | Default gate | Arguments | `body` of the answer |
| --- | --- | --- | --- |
| `GET` | allow | `version_id`, `as` | `text` or `base64`, `content_type`, `metadata`, `size`, `sha256`, `etag`, `version_id`, `modified` |
| `HEAD` | allow | `version_id` | The same without the content |
| `LIST` | allow | `delimiter`, `limit` (1 to 1000), `after` | `objects` (`key`, `size`, `etag`, `modified`), `prefixes`, `next` |
| `PUT` | ask | One of `text`, `json`, `base64`. Also `content_type`, `metadata`, `create_only` | `size`, `sha256`, `etag`, `version_id`, `content_type` |
| `DELETE` | ask | `version_id` | `version_id`, `delete_marker` |

- All file types work: PDF, DOCX, images, audio, video, CSV, Parquet, JSON, and raw bytes. Send binary content as `base64`.
- `GET` gives `text` for a text or JSON type, and `base64` for each other type. `as = "text"` or `as = "base64"` selects it. Bytes that are not UTF-8 always come as `base64`.
- `LIST` uses the key of the path as the prefix. Write the last slash: `my-bucket/reports/`. For the next page, send `after` with the value of `next`.
- `create_only = true` fails with status 412 if the key exists. Without it, `PUT` replaces the object. For an undo, first read the old object, or use a bucket with versions.
  Google Cloud Storage and some older servers do not have this condition.
- `PUT` adds the size and the SHA-256 of the content. The approval shows them, and the journal keeps them.
- A key with `..`, `..;x`, an empty segment, a backslash, a control character, or an encoded form of one of these is refused.

## Settings

```toml
[connections.files]
type = "s3"
base_url = "https://ACCOUNT.r2.cloudflarestorage.com"   # the host only. The bucket is in the path
methods = ["GET", "LIST"]
paths = ["my-bucket/public/*"]
secret_ref = "env://S3_KEYS"                            # ACCESS_KEY:SECRET_KEY, or ACCESS_KEY:SECRET_KEY:SESSION_TOKEN

[plugins.s3]
region = "eu-central-1"                                 # default: from an AWS, R2, or Google host. Each other host: us-east-1
max_bytes = 10485760                                    # for one object, up and down
allow_private_network = false                           # true for a server on your own network. In an operator file only
allow_insecure_http = false                             # true: http to a different computer. In an operator file only
```

| Storage | `base_url` | Secret |
| --- | --- | --- |
| AWS S3 | `https://s3.REGION.amazonaws.com` | Access key of an IAM user or role |
| Cloudflare R2 | `https://ACCOUNT.r2.cloudflarestorage.com` | R2 API token, as an S3 key pair |
| MinIO, Ceph | `https://minio.example.com:9000` | Access key of the server |
| Google Cloud Storage | `https://storage.googleapis.com` | HMAC key for the XML API |

- The plugin sends the bucket in the path, not in the host name.
- The content of an object is in the journal of the run, and a larger one in a compressed file next to it. Raise `max_bytes` only for files that you want there.
- If the connection breaks during a change, the result is `unknown`. unop then asks the operator, and does not send it again.
- There is no upload in parts and no copy between two buckets on the server.
