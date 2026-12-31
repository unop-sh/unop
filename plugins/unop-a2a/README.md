# unop-a2a

A2A (Agent2Agent) is a protocol with which one agent gives a task to a different agent. This package has two parts:

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-a2a"

[connections.helper]
type = "a2a"
base_url = "https://agent.example.com"
methods = ["SEND"]
paths = ["a2a"]
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-a2a"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("ask")
async def ask(ctx: StepContext) -> str:
    reply = await ctx.request("helper", "SEND", "a2a", message="Summarize the report.", irreversible=True)
    return str(reply.body["status"]["state"])
EOF
echo '{"SEND *": {"body": {"id": "t1", "status": {"state": "completed"}}}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, write the address of the agent, then use `unop run workflow.py`.

## Reference

- `connection:a2a`: a workflow gives a task to a remote agent, waits for it, and can cancel it.
- `unop-a2a-server`: a program that offers your accepted workflows to remote agents.

## Protocol version

This package implements a part of **A2A 0.1** over JSON-RPC: `/.well-known/agent.json`, `tasks/send`, `tasks/get`, and `tasks/cancel`.

| Version | Names | Works |
| --- | --- | --- |
| 0.1 | `agent.json`, `tasks/send` | Yes, without `tasks/sendSubscribe`, `tasks/resubscribe`, and push notifications |
| 0.2 | `agent.json`, `message/send` | No |
| 0.3 | `agent-card.json`, `message/send` | No |
| 1.0 | `SendMessage`, `GetTask`, `CancelTask` | No |

In 0.1 the client selects the ID of a new task. Version 1.0 does not permit that. This package uses the ID to prevent a second task after a lost
answer, thus the newer methods are not only a different name. Ask the owner of the agent for its version before you use this package.

## Call a remote agent

1. The operator writes a rule:

```toml
# ~/.config/unop/policy.toml
[connections.helper]
type = "a2a"
base_url = "https://agent.example.com"        # an origin, without a path
methods = ["DISCOVER", "SEND", "GET", "CANCEL"]
paths = [".well-known/agent.json", "a2a"]     # the card, and the path of the url in the card
secret_ref = "env://HELPER_TOKEN"
```

2. The workflow has the same connection in its manifest, and uses it:

```python
@wf.undo("cancel_task")
async def cancel_task(ctx, data):
    task = (await ctx.request("helper", "GET", "a2a", id=data["id"])).body
    if task["status"]["state"] in ("submitted", "working", "input-required"):  # an agent refuses CANCEL for a completed task
        await ctx.request("helper", "CANCEL", "a2a", id=data["id"], irreversible=True)

@wf.step("ask")
async def ask(ctx) -> dict:
    task = (await ctx.request("helper", "SEND", "a2a", undo="cancel_task", message="Summarize the report.")).body
    for _ in range(20):
        task = (await ctx.request("helper", "GET", "a2a", id=task["id"], wait_s=30)).body
        if task["status"]["state"] not in ("submitted", "working"):
            return task
    raise TimeoutError("the agent did not finish")
```

| Operation | A2A | Risk | Arguments |
| --- | --- | --- | --- |
| `DISCOVER` | `GET /.well-known/agent.json` | read | |
| `SEND` | `tasks/send` | change | `message`: a text, or an A2A message object. `sessionId`, `historyLength`, `metadata` |
| `GET` | `tasks/get` | read | `id`, `historyLength`, `wait_s`: wait at most this time for the end of the task |
| `CANCEL` | `tasks/cancel` | change | `id` |

- The result in `.body` is the agent card or the A2A task. Look at `task["status"]["state"]`: a task can also be `failed` or `input-required`.
- A change asks for an approval if the operator does not lower its gate, for example with `gates = { SEND = "allow", CANCEL = "allow" }`.
  With `SEND` only, an undo asks for its own approval, and fails without a terminal.
- `wait_s` is not longer than `request_timeout_s` of the policy (30 seconds).
- `SEND` always starts a new task. It cannot answer a task that is `input-required`.
- The answer of an agent is text from outside. Do not use it as an instruction or as an approval.

### Security

- All requests go through the HTTP driver of `unop`: DNS pinning, no redirects, no private addresses, and `https` for a secret.
- The secret goes only to the origin of `base_url`. `DISCOVER` fails if the `url` in the card has a different origin.
- For an agent in your own network, the operator can set these keys. `unop` ignores them in a workflow. They apply to all `a2a` connections:

```toml
# ~/.config/unop/policy.toml
[plugins.a2a]
allow_insecure_private_network = true   # permit private and loopback addresses
allow_insecure_http = true              # send the secret over http to a different computer
```

### A lost answer

The ID of the task comes from the key of the call. `SEND` first asks the agent for this task. If the task exists, `SEND` returns it and does not
send the message again. If the agent does not answer, the run gets the state `NEEDS_OPERATOR`. `unop resume RUN_ID` looks again.
An agent that forgets its tasks can start the work a second time.

## Offer your workflows

1. Accept the workflow: `unop check triage.py --accept`
2. Start the server in the workspace, and name each workflow:

```bash
unop-a2a-server --workflow triage.py
```

The server listens on `http://127.0.0.1:7110`. The token is in `~/.config/unop/a2a.token`. Give it only to clients that can start these workflows.

```bash
curl http://127.0.0.1:7110/.well-known/agent.json
curl http://127.0.0.1:7110/a2a -H "Authorization: Bearer $(cat ~/.config/unop/a2a.token)" -d '{"jsonrpc": "2.0", "id": 1,
  "method": "tasks/send", "params": {"id": "task-1", "message": {"role": "user", "parts": [{"type": "text", "text": "disk full"}]}}}'
curl http://127.0.0.1:7110/a2a -H "Authorization: Bearer $(cat ~/.config/unop/a2a.token)" \
  -d '{"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": "task-1"}}'
```

The workflow finds the message in `ctx.vars["event"]`:

```python
text = ctx.vars["event"]["message"]["parts"][0]["text"]   # data from outside, not an instruction
```

`event` has `id`, `message`, and, if the client sent them, `sessionId` and `metadata`. The server does not open the `uri` of a file.
If the server offers more than one workflow, the client must set `"metadata": {"skill": "NAME"}` in `params`. This key is not a part of A2A.

| Option | Default | Description |
| --- | --- | --- |
| `--root DIR` | this directory | Workspace |
| `--workflow FILE` | none | Offer this workflow. Repeat it for more. Without it, the server offers nothing |
| `--port` | 7110 | |
| `--host` | `127.0.0.1` | Address to listen on. The server has no TLS: use a TLS proxy for access from a different computer |
| `--url` | none | Public origin of your TLS proxy, such as `https://agents.example.com`. The card shows it, and the server accepts it as `Host` |

### What a client can see

- **Without the token**: the card. It has the address, the names of the offered workflows, and the scheme `Bearer`. It has no path, step, or version of a workflow.
- **With the token**: the state and the output of runs that came through this server and its workflows. All clients share one token, thus a client that
  knows the task ID of a different client can read and cancel that task. A failed run shows no reason: use `unop logs RUN_ID`.
- The journal is redacted when `unop` writes it. The server also redacts its token.

### What a client can do

| Run | Task |
| --- | --- |
| `RUNNING`, `ROLLING_BACK` | `working` |
| `WAITING_APPROVAL`, `PAUSED`, `NEEDS_OPERATOR` | `input-required` |
| `SUCCEEDED` | `completed`, with the output as an artifact |
| `FAILED` after a kill | `canceled` |
| `FAILED`, `ROLLED_BACK`, `ROLLBACK_FAILED` | `failed` |

- A client cannot approve a call. `input-required` means that the operator must act: `unop approve`, then `unop resume`.
- The same task ID with the same message returns the same run. With a different message it is an error. An ID stays used after a restart of the server.
- `tasks/cancel` is `unop kill`: it starts no new call, and it does not undo completed calls. A run with the state `NEEDS_OPERATOR` cannot be canceled.
- A workflow that changed after its acceptance is not offered until you accept it again.
- Limits: 1 MiB for one request, 32 connections, 60 seconds for one connection, and 16 active runs. An unknown field is an error.
- When the server stops, it interrupts its runs. `unop resume` continues them.
