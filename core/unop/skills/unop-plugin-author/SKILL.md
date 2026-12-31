---
name: unop-plugin-author
description: Write a unop-<name> plugin that implements one contract from unop.contracts. Use when a workflow needs a new model runner, connection type, vault, approval method, event sink, memory, tool set such as MCP or a CLI, or trigger.
---

# Write a unop plugin

Choose one seam. `unop docs plugins` shows how a user selects each one.

| Need | Protocol in `unop.contracts` | Plugin ID |
| --- | --- | --- |
| Model or agent SDK | `AgentRunner` | `runner:<name>` |
| Protocol, broker, or infrastructure API | `ConnectionDriver` | `connection:<type>` |
| Vault or secrets manager | `SecretProvider` | `secret:<scheme>` |
| Codeword, chat reply, or TOTP approval | `ApprovalDriver` | `approval:<name>` |
| Notification, log, or metrics | `EventSink` | `events:<name>` |
| Memory, rehydration, or context policy | `SessionDriver` | `session:<name>` |
| MCP server, CLI, or OpenAPI tools | `ToolProvider` | `tools:<set>` |
| Schedule, queue, webhook, or file watcher | `TriggerDriver` | `trigger:<name>` |

The keys of `[plugins.<name>]` are keyword arguments of the constructor. The constructor must have no effect: `unop check`
can call it. Never open a connection, read a secret, or start a process there.

## 1. Package

```text
unop-example/
├── pyproject.toml
├── unop_example/__init__.py
└── tests/test_example.py
```

```toml
[project]
name = "unop-example"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["unop", "example-sdk"]

[project.entry-points."unop.plugins"]
"runner:example" = "unop_example:ExampleRunner"

[build-system]
requires = ["uv_build>=0.10.12,<0.11"]
build-backend = "uv_build"

[tool.uv.build-backend]
module-root = ""
```

To distribute the plugin through Git without a package, put `plugin.toml` in the root of the repository. The user installs
it with `unop plugin add <git-url>`. That command does not install Python dependencies.

```toml
[plugin]
provides = ["runner:example"]
entrypoint = "plugin:ExampleRunner"
```

## 2. Runner

Implement `unop.contracts.AgentRunner`. The constructor must work without arguments.

- `spec(model)` returns the adapter, the SDK version, the model, and true `RunnerCapabilities`.
- `start(req, invoke)` returns `AgentDone`, or `AgentSuspended` before a direct call to a tool with `risk="mutate"`.
- `resume(req, continuation, decisions, invoke)` continues. Call `invoke` for each approved call, with the same `ToolCall.id`.
- Execute each tool through `invoke`. The kernel applies policy, approval, and the journal.

Rules:

1. Do not put a secret or application context in the continuation. The journal stores it.
2. If the SDK cannot save its state, report `mid_step_resume="restart_step"` and call `invoke` directly. The kernel
   suspends the step and starts the runner again after the decision.
3. If the SDK runs generated programs, pass `caller="program"`. Do not give a mutating tool to a program.
4. Return the output as data for `req.output_type`. The kernel validates it.
5. Do not catch `BaseException` around `invoke`. The kernel uses it to suspend.
6. Set SDK retries that repeat a tool call to zero.

## 3. Other seams

- **Connection:** `canonicalize` returns one canonical request or raises `BlockedRequest`. Refuse each operand that the
  remote can read as two actions, for example a shell character. `classify` returns `mutate` if you are not sure. Set
  `idempotent = True` only if the remote removes duplicates by `external_key`. `send` returns effect `none` only with
  evidence that nothing happened; otherwise `unknown`.
- **Secret:** `resolve` returns the value or raises `LookupError`. Do not put the value in a message.
- **Approval:** `ask` returns `True`, `False`, or `None` for no decision yet. Show `action.request`, not the text of a model. An optional
  `receipt(digest)` returns one line of evidence for the journal, without a secret, or `None`.
- **Events:** an event can arrive two times. Use `seq` to remove duplicates.
- **Session:** `hydrate` returns the prompt and the context. The journal stores them. Do not return secrets.
- **Tools:** for an MCP server, use `unop-mcp`. Do not write a new plugin. `risk` is `read` only if the tool changes nothing. Raise `BlockedRequest` if the call had no effect.
- **Executor:** `start` returns the command of a box without network. Mount `visible` read-only, cover `hidden`, and make only `outputs` writable.
- **Storage:** `journal` and `queue` return a `JournalStore` and a `WorkQueue`. Run the crash tests of the core with it, as `unop-postgres` does.
- **Compress:** `open` returns a stream. Its close writes the last bytes and does not close `file`.
- **Archive:** `put` copies one file and returns its address. A second call with the same name must not change the first copy.
- **Trigger:** `listen` calls `await dispatch(payload)` for each event. Authenticate the sender before you dispatch.

## 4. Test offline

Use a scripted model or a local server. For a runner, test these cases: output, a read tool, suspension before a mutation, resume in
a new runner object, and an unavailable tool. Then run a workflow with `runner = "example"` in the manifest and
check `unop check` for the capability warnings.
