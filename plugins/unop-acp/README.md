# unop-acp

`runner:acp` gives an agent call of a workflow to an agent harness that speaks the
[Agent Client Protocol](https://agentclientprotocol.com) (ACP), version 1. A harness is a complete agent program, for
example a coding agent. `unop` starts it, sends the prompt, and gives it the tools of the step. Each call of a `unop` tool
goes through the policy, the approval, the journal, and the undo of `unop`. The plugin uses the standard library only. It
runs on Linux and macOS.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "acp"

[workflow]
name = "try-acp"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-acp"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("answer")
async def answer(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Say hello.", output_type=str))
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
[plugins.acp]
command = ["my-harness", "--acp"]
cwd = "/srv/harness"
EOF
echo '{"agent answer": {"output": "hello"}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

For a real run, put the policy lines into `~/.config/unop/policy.toml`. Replace `my-harness` with the ACP command of your harness.

## Example

1. Install your harness. Sign in to it with its own command. Find its command for ACP in its manual.
2. Make an empty directory for its work: `mkdir -p /srv/harness`.
3. Permit the MCP server `unop` in the settings of the harness. See [Permissions](#permissions).
4. Write the operator policy, `~/.config/unop/policy.toml`:

```toml
tools = ["save_note"]

[plugins.acp]
command = ["my-harness", "--acp"]       # a list. No shell reads it
cwd = "/srv/harness"                    # the harness works here
env = { PATH = "/usr/local/bin:/usr/bin:/bin", HOME = "/home/me", API_KEY = "env://MY_API_KEY" }
```

5. Write `workflow.py`:

```python
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-acp"]
# [tool.unop]
# name = "note"
# runner = "acp"
# tools = ["save_note"]
# ///
from pathlib import Path
from unop import Workflow

wf = Workflow()

@wf.undo("delete_note")
async def delete_note(ctx, data):
    Path(data["path"]).unlink(missing_ok=True)

@wf.tool(risk="mutate", undo="delete_note")
async def save_note(ctx, text: str):
    """Save the text in the file note.txt."""
    Path("note.txt").write_text(text, encoding="utf-8")
    return {"path": "note.txt"}

@wf.step("write")
async def write(ctx) -> str:
    return await ctx.agent.run("Save a short note about the sea. Use the tool save_note.", tools=["save_note"])
```

6. Do `unop check workflow.py --accept`, then `unop run workflow.py`. The run stops before `save_note` and shows the
   approval. Do `unop approve <approval_id>`, then `unop resume <run_id>`.

## Settings

Only an operator file can have `[plugins.acp]`. A workflow or a model cannot change it.

| Key | Value |
| --- | --- |
| `command` | The program and its arguments, as a list. Other users of the computer can see arguments: put no secret here |
| `socket` | Instead of `command`: the absolute path of the Unix socket of a harness that runs already |
| `cwd` | Necessary. The absolute path of the directory where the harness works |
| `env` | All variables of the harness. It gets no other variable of `unop`. A value is a text, or a secret as `env://NAME` or `file:///path` |
| `timeout_s` | 600. The longest time without a tool call or an answer. The wait for an approval does not count |
| `bridge` | The command that starts `bridge.py`, if the harness cannot use the Python of `unop`. See [Isolation](#isolation) |

`unop` removes the secrets of `env` from the text of the harness. ACP has no general model names: set the model in the
harness, not in the workflow.

## How the harness gets the tools

ACP has no tools that the client defines. Its standard way is a list of MCP servers in `session/new`. Each ACP harness
must support an MCP server on stdio, and HTTP is optional. Thus this plugin uses stdio:

- The harness starts the small program `bridge.py`. This program only copies messages to a Unix socket of `unop`.
- The socket is in a new directory that only your user can open. The bridge must also send a random secret. The secret is
  different for each session, and it goes through `env`, not through the arguments.
- The server has exactly the tools of the agent call. It supports the MCP versions from `2024-11-05` to `2025-11-25`,
  not the versions without `initialize`.

## Approvals and resume

- Before a mutating tool, the harness waits and `unop` asks. If the decision comes in the same process, the harness
  continues with the result.
- If the run stops for the decision, `unop` ends the harness. After the approval, `unop resume` does the call one time and
  starts the harness again. If the harness supports `session/load`, it gets its old session. If not, it gets a new session
  with the first prompt. In both cases it also gets the list of the completed calls and their results.
- If the harness makes a completed call again with the same arguments, it gets the stored result. The call has no second
  effect. If the arguments are different, it is a new call, and `unop` asks again. Read the arguments before you approve.
- For each runner, the journal of `unop` has the prompt, the arguments, and the results. This plugin writes no other copy
  of the prompt.
- A refusal by the policy or by a person ends the step. The harness gets an error result, and nothing is sent.
- At the end, after an error, and after `unop kill`, `unop` sends `session/cancel` if the harness still works. It waits a
  few seconds, then it ends the process group.

## Permissions

A harness has its own actions, for example a shell and file changes. **These actions do not go through `unop`.** The policy
does not see them, the journal does not have them, and `unop rollback` cannot undo them.

- `unop` tells the harness that it has no file and no terminal functions for it.
- If the harness asks for permission, `unop` always refuses and shows a warning.
- A harness can also ask before it uses a tool of `unop`. `unop` refuses this too, because it cannot verify the question.
  Permit the MCP server `unop` in the settings of the harness. This is safe: the gate of `unop` still applies.
- A harness does not have to ask. ACP cannot prevent an action of the process. In its own settings, set the shell and the
  file changes to off or to "ask".

## Isolation

The harness is a program with the rights of your user. Without isolation it can read your files, and it can change the
operator policy and the journal. The limit is the isolation of the process, for example a container, a sandbox, or a
different user. `unop run --isolate` isolates the workflow code, not the harness.

This example for Linux uses Bubblewrap. The harness sees a read-only system, an empty home directory, and `/srv/harness`:

```toml
[plugins.acp]
command = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/home", "--tmpfs", "/root",
           "--bind", "/srv/harness", "/srv/harness", "--unshare-pid", "--die-with-parent", "my-harness", "--acp"]
bridge = ["/usr/bin/python3", "-I", "/opt/unop/bridge.py"]
cwd = "/srv/harness"
env = { PATH = "/usr/bin:/bin", HOME = "/srv/harness" }
```

- `my-harness` must not be below `/home`. The network stays available.
- `bridge` is necessary if the Python of `unop` is not visible inside. Copy `unop_acp/bridge.py` to `/opt/unop`. It needs
  Python 3 only.
- A container also needs these items inside, at the same paths: `cwd`, the program of `bridge`, and the directory of the
  socket. This directory has the name `unop-acp-*` and is in the temporary directory. Set `TMPDIR` for `unop` to a
  directory that you mount.

## Limits

- One line of the harness: 8 MiB. One line with a tool call: 1 MiB. One agent call: 200 tool calls and 100,000 messages for
  each session. Output: 4 Mi characters.
- The stderr of the harness is not shown. If the harness does not start, do its command in a terminal.
- With `socket`, `unop` cannot end the harness process. It cancels the turn and closes the connection. A Unix socket is not
  a standard transport of ACP. The messages are the same as on stdio.
- If `unop` itself is stopped with `SIGKILL`, the harness only sees the end of its stdin. ACP programs must stop then, but
  `unop` cannot make sure of it.
- A child process that leaves the process group of the harness is not stopped. A container or `--unshare-pid` prevents this.
- `usage` is empty, because ACP has no stable token counts.
