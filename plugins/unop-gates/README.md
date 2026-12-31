# unop-gates

`approval:compose` combines approval plugins. For example: a policy server **and** a security key, or two of three people.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-gates"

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
approval = "compose"

[plugins.compose]
quorum = { required = 2, drivers = ["terminal", "terminal"] }
EOF
echo '{"POST https://tickets.example.com/notes": {"status": 201, "body": {"id": 7}}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

The plan shows the gate. For a real run, put the policy lines into `~/.config/unop/policy.toml`.

## Reference

Install each plugin that you name here, and put its settings in its own table. Only the operator policy counts. A workflow cannot change a gate.

```toml
# operator policy: ~/.config/unop/policy.toml
approval = "compose"

[plugins.compose]
all = ["opa", "fido2"]

[plugins.opa]
url = "http://127.0.0.1:8181/v1/data/unop/decision"
```

A gate has exactly one of these keys:

```toml
all = ["opa", "fido2"]                                                   # each driver must approve
any = ["touchid", "codeword"]                                            # one driver is sufficient
quorum = { required = 2, drivers = ["a", "b", "c"] }                     # 2 of 3, from different persons
escalate = { primary = "touchid", timeout_s = 60, fallback = "codeword" }  # after 60 seconds, ask a different driver
workflow = { path = "~/verify.py", timeout_s = 60 }                      # a workflow decides
```

`terminal` is the question `Approve? [y/N]` of `unop` itself. It needs no plugin.

## Results

`unop` asks the drivers one after the other, in the written order. It stops as soon as the result is known.

| Gate | Approved | Denied (final) | The run waits (exit code 75) |
| --- | --- | --- | --- |
| `all` | Each driver approved | At the first denial | At the first driver without an answer. The drivers after it are not asked |
| `any` | At the first approval | All drivers denied | All drivers were asked, none approved, and one or more gave no answer |
| `quorum` | At approval number `required` | So many drivers denied that `required` is not possible | `required` is not possible now, but is possible later |
| `escalate` | The primary approved in time, or the fallback approved | The primary denied in time, or the fallback denied | The fallback gave no answer |
| `workflow` | `approved` is true | `approved` is false | Each other result |

- `escalate` asks the fallback if the primary gave no answer, or if `timeout_s` ended. A denial of the primary is final. A late answer does not count.
- If a driver fails with an error, the step fails and the action does not start. This is the same without `unop-gates`.
- An action that expired during the questions is denied.

## Different persons

A `quorum` counts each person one time, also if the person answers in two gates. `distinct_principals = false` in the quorum switches this off: then each driver counts.

| Driver | Who answered |
| --- | --- |
| `terminal`, `codeword`, `touchid` | The system user of the process, for example `uid:501` |
| `fido2` | The principal of the key that signed |
| A driver without `principal(digest)`, for example `opa`, and a verifier | The driver itself |

- An answer of a person who already answered is not recorded. The gate stays open for a different person, and the message says who answered.
- `terminal`, `codeword`, `touchid`, and `fido2` can be in one quorum more than one time: `drivers = ["terminal", "terminal"]` needs two system users. The second place has the name `terminal#2`.
- `unop` cannot know that `uid:501` and the key of `alice@example.com` are one person. Use one kind of name in a quorum.
- `unop approve --as NAME` is a claim, and thus not a person. If only a server that signs in persons (`unop-daemon` or `unop-hub` with `unop-access`) can start `unop`
  as its system user, set `trust_as = true` in `[plugins.compose]`. Then `alice` and `bob` are two persons in the gate `terminal`.

## Answer one gate

Each answer is an event in the journal, with the gate, the person, and the evidence. The hash chain covers it. A resume or a restart does not ask an answered gate again.
The no of a system is the exception: a policy server or a verifier workflow gets the question again, because a ticket can get its approval later.

```bash
unop approve ap-...                  # your answer in the gate terminal
unop approve ap-... --gate fido2     # this gate asks for its proof now
unop approve ap-... --deny           # stops the action. Each person can do this
```

The output shows the progress: `quorum 2/3: 1 of 2 distinct principals approved: uid:501`. The last answer that is necessary grants the approval, and `unop resume` continues the run.
`--gate terminal --deny` is only your answer in this gate.

## Gates in gates

Write a gate as an inline table, or give it a name and refer to it as `gate:NAME`:

```toml
[plugins.compose]
all = ["opa", "gate:people", { any = ["touchid", "codeword"] }]

[plugins.compose.gates.people]
quorum = { required = 2, drivers = ["alice", "bob", "carol"] }
```

A name without `gate:` is always a plugin. At most 4 gates can be in each other. `max_gate_depth` in `[plugins.compose]` changes this limit (1 to 16).

These settings are errors, and `unop run` does not start the workflow: an unknown key, an empty list, a plugin that is not installed, the same name two times in one
gate (see above for `quorum`), one driver that can count two times in a `quorum` through a gate in it, gates that refer to each other in a cycle, `compose` as a driver, a
gate that no other gate uses, and a gate with the name of an approval plugin.

## A workflow that decides

```python
# /// script
# [tool.unop]
# name = "verify"
# ///
from unop import Workflow
from unop_gates import ApprovalVerdict

wf = Workflow()

@wf.step("judge")
async def judge(ctx) -> ApprovalVerdict:
    request = ctx.vars["action"]["request"]     # connection, op, target, args, secret_ref
    return ApprovalVerdict(approved=request["op"] != "DELETE", reason="this workflow refuses DELETE")
```

Accept it one time for each version: `unop check ~/verify.py --accept`. Until then the run waits, and the message shows this command.

- `path` is absolute or starts with `~`. The workflow runs in its own process, in its own folder, for `timeout_s` seconds at most (default 60).
- `ctx.vars["action"]` also has `digest`, `run_id`, `step_id`, `undo`, and `expires_at`. It contains no secret value. Its text can come from outside: use it as data.
- The output must be exactly `approved` (a Boolean) and `reason` (500 characters at most). An error, a timeout, a different output, or a verifier that itself needs an approval is no answer. It is never an approval.
- A verifier cannot start a verifier, and it cannot use workflow hooks. Let it only read: a timeout stops it immediately.
- If your operator policy has a rule for each connection, tool, and plugin of the verifier, `unop` does not ask for the acceptance. This is a rule of the core.

## Receipt

The driver gives the names of the drivers that decided, and their own receipts, in 300 characters at most (100 for each driver):
`quorum 2/3: opa, fido2 (alice@example.com SHA256:...)`

## Limits

- An answer stays valid until the approval expires, also if you change the settings of its driver. To drop the answers, deny the approval.
- The fallback of `escalate` cannot get an answer from `unop approve`: its time comes only during `unop resume`.
- `terminal`, `codeword`, `opa`, and `cedar` cannot be the primary of `escalate`. Use `any = [...]` for them. A driver that waits for a line in the terminal cannot be
  stopped by Python: the next line that you type would go to the primary and not to the fallback. A different plugin that you use as the primary must stop when `unop` cancels it.
- `opa` and `cedar` give no vote in a gate if their policy has no decision or if the server does not answer. They do not ask in the terminal there:
  one person cannot give two votes. For a person as the replacement, write `any = ["opa", "terminal"]`.
- This plugin proves that the configured drivers gave these answers in this process. It is not a wall against a program with your user rights, which can change the policy file.
