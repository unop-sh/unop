# A digest of alerts by mail

**Turns a list of alerts into one short mail, and can send it to one fixed address only.**

## Try it in 15 seconds

In the directory of this repository, after `uv sync --all-packages`:

```bash
uv run unop check examples/webhook-ops-digest/workflow.py --accept
uv run unop run examples/webhook-ops-digest/workflow.py --dry-run --fixtures examples/webhook-ops-digest/fixtures.json
```

The first command shows the plan. Answer `y` to accept this version. The dry run sends nothing and needs no secret. `fixtures.json` has the answer of the model.

## Ask your AI to customize this

Open an assistant that can run commands on your computer in the folder of this repository, and say one sentence, with your own words:

```text
Copy examples/webhook-ops-digest and change it for the alerts of PRODUCT, with one mail to ops@example.com.
```

It works on a copy, checks it, tells you what it assumed, and stops. You accept the new version.

**For the assistant:** follow `AGENTS.md`. Keep the check of each field, the model without tools, and the fixed address and subject in the code. Do not start a server for the user.

## What it does

A monitoring system sends a list of alerts to a webhook. A model writes a short digest, and the workflow sends it by mail to one fixed address.

- **Nothing listens now.** `enabled = true` in `workflow.py` only permits the webhook. It has no effect until you start `unop-daemon`.
- **The alerts are data.** The workflow checks each field. The model gets the alerts as context, has no tools, and writes only the text of the mail.
- **No secret is in the files.** `env://DIGEST_HOOK_SECRET` and `env://SMTP_LOGIN` are names of environment variables.

## The real run

The real run uses the example event in `workflow.py`. It needs your model and your mail server. First do the changes below.

```bash
uv run unop run examples/webhook-ops-digest/workflow.py
```

## Start it with the webhook

```bash
export DIGEST_HOOK_SECRET=$(openssl rand -hex 32)
uv run unop-daemon --root examples/webhook-ops-digest
```

In a second terminal with the same `DIGEST_HOOK_SECRET`, send a signed event:

```bash
body='{"alerts":[{"host":"db-1","severity":"high","text":"The disk is 91 % full."}]}'; now=$(date +%s)
sig=$(printf '%s.%s' "$now" "$body" | openssl dgst -sha256 -hmac "$DIGEST_HOOK_SECRET" | sed 's/^.* //')
curl http://127.0.0.1:7070/hooks/ops-digest -H "X-Unop-Timestamp: $now" -H "X-Unop-Signature: sha256=$sig" -d "$body"
```

Without the policy below, the mail waits for an approval on the page of the daemon.

## For real use

- In `workflow.py`, change `model`, the `base_url` of the mail server, and `sender`. Change the recipient in `paths` and in `send_digest`.
- Set `OPENAI_COMPAT_BASE_URL` to the address of your model, and `OPENAI_COMPAT_API_KEY` if it needs a key. Default: a model server on this computer, see
  [unop-openai-compat](../../plugins/unop-openai-compat/README.md).
- Set `SMTP_LOGIN` (`user:password`). The daemon needs these variables too.
- Accept the new version with the first command. The daemon refuses a version that you did not accept.

## Operator policy

This policy permits mail to this one recipient without a question. All other recipients are refused.

```toml
# ~/.config/unop/policy.toml
[connections.mail]
type = "smtp"
base_url = "smtps://smtp.example.com"
methods = ["SEND"]
paths = ["ops@example.com"]
secret_ref = "env://SMTP_LOGIN"
gates = { SEND = "allow" }
```

This file is for all workflows of your user. With a `[connections]` table, `unop` refuses each connection that is not in it.
