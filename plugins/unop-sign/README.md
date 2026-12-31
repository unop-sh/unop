# unop-sign

Signed receipts of runs. A receipt shows a later change of the requests, approvals, results, or output of a run.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-sign"

[connections.tickets]
base_url = "https://tickets.example.com"
methods = ["POST"]
paths = ["/notes"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("note")
async def note(ctx: StepContext) -> str:
    reply = await ctx.request("tickets", "POST", "/notes", json={"text": "hello"}, irreversible=True)
    return str(reply.body["id"])
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
events = ["sign"]

[plugins.sign]
key = "~/.config/unop/receipt.key"
public_key = "~/.config/unop/receipt.key.pub"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run signs nothing. For a real run, make the key as shown below.

## Reference

The journal of `unop` gives each event of a run the hash of the event before it. `unop-sign` signs the last hash.

```bash
unop sign --new-key ~/.config/unop/receipt.key
```

```toml
# ~/.config/unop/policy.toml
events = ["sign"]

[plugins.sign]
key = "~/.config/unop/receipt.key"
public_key = "~/.config/unop/receipt.key.pub"
```

Each run now writes `.runtime/receipts/RUN_ID.json` when it ends, and again after a rollback. To sign one run by hand, use `unop sign RUN_ID`.

## Verify

```bash
unop sign --verify RECEIPT.json --public-key receipt.key.pub
```

This needs the receipt and the public key only. `--journal` also compares the journal in the current directory with the receipt. Exit code 0 means
correct.

## Sigstore, KMS, or another signer

`sign_command` and `verify_command` replace the Ed25519 key. `{message}` and `{signature}` are file paths. The sign command writes the signature to
`{signature}` or to its standard output. The verify command exits with 0 only for a correct signature.

```toml
[plugins.sign]
sign_command = ["cosign", "sign-blob", "--yes", "--key", "awskms:///alias/receipts", "--output-signature", "{signature}", "{message}"]
verify_command = ["cosign", "verify-blob", "--key", "receipts.pub", "--signature", "{signature}", "{message}"]
```

## What a receipt proves

- The holder of the key signed these events, in this order, with these requests. A change, or a missing event, makes the check fail.
- It does not prove that the computer told the truth when it wrote the event. A person who has the key and the journal can make a new receipt. Keep
  the key, or the receipts, where the person who runs workflows cannot change them.
- A receipt contains the requests with redacted secrets, and digests of the responses and the output.
- `unop` cannot sign a run that an older version started, because its events have no hash.
