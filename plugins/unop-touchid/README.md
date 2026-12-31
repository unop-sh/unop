# unop-touchid

Approve an action with your finger on the Touch ID sensor of your Mac. macOS shows a window with the step, the operation, the
target, and the first 16 characters of the action digest.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-touchid"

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
approval = "touchid"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run opens no window. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

```toml
# operator policy: ~/.config/unop/policy.toml
approval = "touchid"

[plugins.touchid]         # optional
allow_password = false    # true: the login password is also permitted
timeout_s = 120           # 1 to 600. After this time, the window closes and the run waits
```

You need macOS, an enrolled finger, and the Command Line Tools of Apple (`xcode-select --install`).

Try the window. It approves nothing:

```bash
uv run python -c "import asyncio, time; from unop.contracts import Action, Request; from unop_touchid import TouchIdApprovalDriver as T; print(asyncio.run(T().ask(Action('0123456789abcdef', 'test', 'test', Request('api', 'POST', 'https://example.com', {}), None, int(time.time()) + 60))))"
```

It prints `True` for your finger, `False` for **Deny**, and `None` for no decision. The window has the name `swift-frontend`, because
the system program `/usr/bin/swift` runs the helper. The helper starts in a few seconds.

## Answers

| What occurs | Result |
| --- | --- |
| Your finger matches | Granted, for this action only |
| You select **Deny** | Denied. This is final for this action |
| The finger does not match, Touch ID is locked or not available, macOS closes the window, or the time ends | No decision. The run waits. `unop resume RUN_ID` asks again |
| The helper stops, or its answer is not for this request | No decision |
| The approval time of the action is over | Denied |

- Each action needs its own touch. The plugin and macOS do not use an earlier touch or screen unlock again.
- unop writes the complete request to stderr before the window opens. Long text in the window ends with `[CUT: the terminal has all]`.
  Compare the digest in the window with the digest in the terminal.
- Only one window is open at a time.

## When no window opens

The run waits, and unop writes the reason, if one of these is true:

- The system is not macOS.
- The process is in an SSH session (`SSH_CONNECTION`, `SSH_CLIENT`, or `SSH_TTY` is set).
- The process is a launchd job (`XPC_SERVICE_NAME` has the label of a job), or is not in a desktop session.
- A different user has the screen.
- The Command Line Tools are not installed.

A terminal is not necessary, because macOS shows the window. If a `tmux` server started in an SSH session, start a new one at the Mac.

## Your own verifier

`verifier = ["/absolute/path/program", "argument"]` in `[plugins.touchid]` starts your program and not Touch ID, on each system.
Your program must decide if a person is there. It does not get your other environment variables, for example API keys.

It reads one JSON object from stdin: `nonce`, `digest`, `reason` (the text for the person), `allow_password`, and `timeout_s`. It writes
one line, `<nonce> <digest> granted` or `<nonce> <digest> denied`, and ends with exit code 0. All other output is no decision.

## What this proves

The receipt in the journal has the answer, the method, the user ID, the time, and the digest. It shows that macOS accepted a finger that is enrolled
on this Mac at that time. With `allow_password = true`, it can also be the login password. With a verifier, it shows only that your
program gave the answer. macOS gives no signature, thus the receipt is not a cryptographic proof for other people. `unop-fido2` gives a signature.

**Limit:** a program with your user rights can change this plugin, the policy, or the journal. Touch ID stops an agent that acts only
through `unop`. It does not stop an agent that has a free shell under your account.
