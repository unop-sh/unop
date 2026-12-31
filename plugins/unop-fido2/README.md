# unop-fido2

Approve an action with a touch of a FIDO2 security key. The key signs the digest of this one action.
The program `ssh-keygen` of OpenSSH does the work (tested with version 9.9).

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-fido2"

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
approval = "fido2"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run needs no key. For a real run, continue with [Start](#start).

## Start

1. Connect the security key. Make a key and register it:

   ```bash
   python -m unop_fido2 enroll --principal alice
   ```

   The command shows what it does, and asks before it adds your key to `~/.config/unop/allowed_signers`.
2. Select the driver in the operator policy:

   ```toml
   # ~/.config/unop/policy.toml
   approval = "fido2"
   ```
3. Start a run in a terminal. `unop` shows the action. Touch the key to approve it.

Without a terminal, without the security key, or without a touch in 120 seconds, the run waits (exit code 75).
`unop resume RUN_ID` asks again. To refuse an action, use `unop approve --deny APPROVAL_ID`.

## Settings

All settings are optional. Only the operator policy can set them.

```toml
[plugins.fido2]
key = "~/.config/unop/fido2_key"
allowed_signers = "~/.config/unop/allowed_signers"
program = "/usr/bin/ssh-keygen"
provider = "/path/to/library"     # a FIDO2 library for ssh-keygen. Default: the support in ssh-keygen
require_pin = false               # true: the signature must also prove a PIN or a fingerprint
```

- Paths are absolute or start with `~`.
- **macOS:** the `ssh-keygen` of the system can be without FIDO2 support. Then install a different OpenSSH and set `program`,
  or set `provider`. Give `enroll` the same value with `--program` or `--provider`.
- For `require_pin = true`, make the key with `enroll --pin`.
- `enroll --resident` also keeps the key handle on the security key. On a new computer, get it with `ssh-keygen -K`.
- `enroll --public-key FILE` registers a key that you have. No command overwrites a file or changes an old line.
- `unop` removes all variables that start with `SSH_` from the environment of `ssh-keygen`, for example `SSH_SK_PROVIDER`,
  `SSH_ASKPASS`, and `SSH_AUTH_SOCK`. Thus it does not use an ssh-agent.

## What it proves

An approval needs all of these:

- The signature is from a key in `allowed_signers`, and is valid for this action digest and the namespace `unop-approval-v1`.
- The key type is `sk-ssh-ed25519` or `sk-ecdsa-sha2-nistp256`. Software keys and certificates are refused.
- The signature has the flag that a person touched the key. `ssh-keygen -Y verify` does not require this flag. The plugin does.
- The approval request is not expired, before and after the touch.
- No other user can write `allowed_signers` or its directories. Windows and macOS access lists are not checked.

A bad signature is not a denial. The run waits, thus a wrong key does not stop your work for good.

The approval journal gets `principal=alice signature=sha256:...`. The name comes from `allowed_signers`, not from the signer.
The digest is the SHA-256 of the binary signature (the decoded base64 text).

**Limit:** the key has no screen, and a program with your user rights can change `allowed_signers`, the policy, or the text that
you see. The plugin proves a touch of a registered key for one digest. It is not a wall against such a program.

`enroll` cannot prove that a public key comes from real hardware, because it checks no attestation. Register only keys that you made.

## Check a signature by hand

The signed bytes are exactly the UTF-8 text of the digest, without a newline.

```bash
printf %s "$DIGEST" | ssh-keygen -Y sign -f ~/.config/unop/fido2_key -n unop-approval-v1 > action.sig
python -m unop_fido2 verify "$DIGEST" action.sig      # prints the principal and the signature digest. Exit code 1: not good
```

## Your own verifier

A Python program can give an object with `async verify(digest, signature) -> str | None`:
`Fido2ApprovalDriver(verifier=...)`. The plugin checks the key type and the touch flag before it calls the object.
