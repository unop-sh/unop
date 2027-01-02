# unop-mail

Optional. Send mail with SMTP, read it with IMAP or POP3, get notifications, and start runs from new mail. It uses only the standard library.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-mail"

[connections.mail]
type = "smtp"
base_url = "smtps://smtp.example.com"
methods = ["SEND"]
paths = ["ann@example.com"]
secret_ref = "env://SMTP_LOGIN"

[plugins.smtp]
sender = "unop@example.com"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-mail"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("tell")
async def tell(ctx: StepContext) -> str:
    reply = await ctx.request("mail", "SEND", "ann@example.com", subject="Hi", text="Hello", irreversible=True)
    return str(reply.body["message_id"])
EOF
echo '{"SEND *": {"body": {"message_id": "<1@example.com>"}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, set `SMTP_LOGIN` to `user:password`, then use `unop run workflow.py`.

## Reference

```bash
uv pip install "unop-plugins[mail]"
```

## Send

```toml
[connections.mail]
type = "smtp"
base_url = "smtps://smtp.example.com"      # TLS, port 465. smtp:// uses STARTTLS, port 587
methods = ["SEND"]
paths = ["*@example.com"]                  # who can get mail
secret_ref = "env://SMTP_LOGIN"            # user:password

[plugins.smtp]
sender = "unop@example.com"
```

```python
await ctx.request("mail", "SEND", "ops@example.com", subject="Disk full", text="Details", irreversible=True)
```

- The path is the recipient, thus `paths` decides who can get mail. One request has one recipient. There is no Cc or Bcc.
- A subject with a line break is refused. `html` is optional.
- `SEND` asks for approval by default. If the connection breaks at the end, the result is `unknown`, and unop does not send again by itself.

## Read

| Connection | Reads | Changes, ask for approval by default |
| --- | --- | --- |
| `type = "imap"`, `imaps://` or `imap://` | `SEARCH` folder: `query`, `limit`. `FETCH` folder: `uid` | `DELETE` marks. `UNDELETE` takes the mark away. `EXPUNGE` erases a marked message. `MOVE` |
| `type = "pop3"`, `pop3s://` or `pop3://` | `LIST`. `RETR` uid | `DELE` uid erases |

```python
found = await ctx.request("inbox", "SEARCH", "INBOX", query='UNSEEN FROM "alerts"')
mail = await ctx.request("inbox", "FETCH", "INBOX", uid=found.body["uids"][0])
await ctx.request("inbox", "MOVE", "INBOX>Done", uid=mail.body["uid"], undo="move_back")   # the body has new_uid
```

- A read does not mark a message as read.
- For `MOVE`, the path has both folders. `paths = ["INBOX>Done"]` permits only this target. `INBOX*` also permits each target.
- The text of a mail comes from a stranger. Do not trust it. The policy and the approvals stay in force if a model reads it.
- Attachments: names and types only. Folder names and queries: ASCII only. Maximum size of a mail: 10 MB.

## Start a run for new mail

```toml
trigger = "imap"                           # or "pop3"

[plugins.imap]
url = "imaps://imap.example.com"
secret_ref = "env://IMAP_LOGIN"
folder = "INBOX"
query = "UNSEEN"                           # imap only
interval_s = 60
```

`unop listen workflow.py` starts one run for each new message. `ctx.vars["event"]` has the headers and the `uid`, not the text.
Mail from before the start is not reported. For that, set `existing = true`: each start then reports all messages again.

## Notifications

```toml
events = ["smtp"]

[plugins.smtp]
url = "smtps://smtp.example.com"
secret_ref = "env://SMTP_LOGIN"
sender = "unop@example.com"
to = ["oncall@example.com"]
events = ["approval.requested", "step.failed", "run.FAILED", "control.kill"]   # this is the default
```

A notification has the operation and the target of a request, not its arguments.

## Connection rules

- Without TLS the plugin sends no password and no mail. The certificate must be valid. `ca_file` adds a private CA: `ca_file = "~/ca.pem"` in `[plugins.smtp]`, `[plugins.imap]`, or `[plugins.pop3]`.
- For a local test server, the operator can set `allow_insecure_smtp`, `allow_insecure_imap`, or `allow_insecure_pop3 = true` in `[plugins.<name>]`
  of `policy.toml`. In a workflow file, the key has no effect.
- The user can also be in `base_url`, for example `imaps://ops@imap.example.com`. The secret is then only the password. A user with `@` must be in the secret.
- Only a password works. There is no OAuth.
