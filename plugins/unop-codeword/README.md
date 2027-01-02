# unop-codeword

Approve an action with a one-time codeword. Do the work, stop at the dangerous action, and continue only with the word.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-codeword"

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
approval = "codeword"
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, put the policy lines into `~/.config/unop/policy.toml`. Then make a word with `python -m unop_codeword new`.

## Reference

```toml
# operator policy: ~/.config/unop/policy.toml
approval = "codeword"

[plugins.codeword]        # optional
attempts = 5
store = "/path/to/codewords.json"
```

```bash
python -m unop_codeword new --hours 8        # prints the word one time
python -m unop_codeword new --own            # type your own word
python -m unop_codeword new --run RUN_ID     # valid for one run only
python -m unop_codeword clear
```

In a terminal, `unop run` and `unop resume` show the action and ask for the word. Without a terminal, set
`UNOP_CODEWORD` for one command: `UNOP_CODEWORD=... unop resume RUN_ID`. Without a word, the run waits.

- One word approves one action. Make one word for each action.
- The file `~/.config/unop/codewords.json` has mode 0600 and only salted scrypt hashes.
- After 5 wrong words, all words are removed and the action is denied.
- To refuse an action, use `unop approve --deny APPROVAL_ID`.

**Limit:** a program with your user rights can make its own word. A codeword stops an agent that acts only through
`unop`. It does not stop an agent that has a free shell under your account.
