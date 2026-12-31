# unop-mcp

MCP servers as agent tools for `unop`. It uses the official `mcp` SDK, for stdio and streamable HTTP.
It can also [start a run](#start-a-run-for-a-notification) for a notification of a server, and
[send the events of a run](#send-the-events-of-a-run-to-a-server) to a server. Both are off until you name them.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. `HOME=$PWD` keeps your own operator policy as it is. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "openai-compat"
tools = ["mcp__files__read_file"]

[workflow]
name = "try-mcp"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-openai-compat", "unop-mcp"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("answer")
async def answer(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Read notes.txt.", output_type=str, tools=["mcp__files__read_file"]))
EOF
mkdir -p .config/unop
cat > .config/unop/policy.toml <<'EOF'
tools = ["mcp__files__read_file"]

[plugins.mcp]
read_only = ["files__read_file"]

[plugins.mcp.servers.files]
command = "my-file-server"
EOF
echo '{"agent answer": {"output": "hello", "calls": [{"tool": "mcp__files__read_file", "args": {"path": "notes.txt"}}]}, "tool mcp__files__read_file": {"output": "hello"}}' > fixtures.json
HOME=$PWD unop check workflow.py
HOME=$PWD unop run workflow.py --dry-run --fixtures fixtures.json
```

A dry run starts no server. For a real run, put the policy lines into `~/.config/unop/policy.toml`. Replace `my-file-server` with your server, and select your `runner`.

## Reference

```toml
# operator policy: ~/.config/unop/policy.toml
tools = ["mcp__files__read_file", "mcp__files__write_file"]

[plugins.mcp]
config = ".mcp.json"                    # optional, relative to the current directory
read_only = ["files__read_file"]        # these tools do not ask for approval
timeout_s = 60
allow_insecure_http = false             # true: send headers over http, for a private network

[plugins.mcp.servers.files]             # or define a server here
command = "my-file-server"
args = ["--root", "/srv/data"]
env = { TOKEN = "env://FILES_TOKEN" }

[plugins.mcp.servers.search]
url = "https://mcp.example.com/mcp"
headers = { Authorization = "Bearer ${SEARCH_TOKEN}" }
```

- The manifest and the operator policy must both list a tool as `mcp__<server>__<tool>`.
- Each tool is a mutation without undo, and asks for approval, until the operator puts it in `read_only`.
  The `readOnlyHint` of a server has no effect, because the server writes it.
- Use `env://NAME` or `${NAME}` in `env` and `headers`. `command`, `args`, and `url` cannot have a variable.
  The plugin removes these values from results and errors.
- An error result of a mutating tool stops the run in `NEEDS_OPERATOR`: the tool ran, and its effect is not known.
- The plugin starts each configured server at the first use and stops it at the end of the command. The stderr of a
  server is not shown.
- Sampling, elicitation, roots, OAuth sign-in, and the obsolete SSE transport are not available.

## Start a run for a notification

An MCP server can say that something changed. `unop listen` then starts one run of your workflow for it.

```toml
# in the workflow
trigger = "mcp-events"
```

```toml
# operator policy: ~/.config/unop/policy.toml
[plugins.mcp-events]
resources = ["file:///srv/data/report.csv"]            # notifications/resources/updated for these resources
methods = ["notifications/tools/list_changed"]         # other notifications that can start a run
channels = { "build.finished" = { branch = "main" } }  # event names and arguments of the Events extension
interval_s = 10                                        # minimum time between the starts of two runs
timeout_s = 60                                         # for one answer of the server
allow_insecure_http = false                            # true: send headers over http, for a private network

[plugins.mcp-events.server]                            # one server, with the same keys as [plugins.mcp.servers.<name>]
command = "my-file-server"
args = ["--root", "/srv/data"]
env = { TOKEN = "env://FILES_TOKEN" }
```

Set `resources`, `methods`, or `channels`. The others are optional. Then accept the workflow and start it:

```bash
unop listen workflow.py           # stop with Ctrl-C or SIGTERM
```

The workflow gets the notification as `ctx.vars["event"]`:

```json
{"method": "notifications/resources/updated", "params": {"uri": "file:///srv/data/report.csv"}}
```

**What can start a run**

| Setting | Notification | Server |
| - | - | - |
| `resources` | `notifications/resources/updated`. The plugin subscribes to each URI. The server can also name a part of the resource | each protocol version |
| `methods` | `notifications/tools/list_changed`, `notifications/prompts/list_changed`, `notifications/resources/list_changed` | each protocol version |
| `methods` | a custom method, with its exact name, such as `notifications/acme/build` | see below |
| `channels` | `notifications/events/event`, with `eventId`, `name`, `timestamp`, `data` | with the extension `io.modelcontextprotocol/events` |

- All other notifications are ignored. A custom method passes only if you name it.
- The specification does not define custom methods. In protocol 2026-07-28, a server must not send a type that the client
  did not request, and a client cannot request a custom method. Use `channels` for such a server.
- The Events extension is the standard way for custom events. It is in beta. The plugin uses its push mode (`events/stream`),
  and starts from the present time. Poll mode, webhooks, stored cursors, and arguments that must also go into an HTTP header
  (`x-mcp-header`) are not available.
- `resources/updated` has only the URI. The plugin does not read the resource. The workflow can do that.

**A notification is data from outside**
- It does not approve an action, change a policy, or select a workflow. Do not use its text as a command.
- The plugin removes the values of `env` and `headers` from it.
- Runs do not overlap. At most 100 events wait, and an event has at most 64 KiB. The plugin drops the others and writes
  a line to stderr. Equal `updated` or `list_changed` notifications that wait become one run.

**When the connection ends**
- If the first connection fails, `unop listen` stops with an error. Later, the plugin connects and subscribes again. The wait
  increases from 1 s to 60 s.
- Notifications during that time are lost, and the server does not say so. Events that wait are lost when `unop listen` stops.
  If each change matters, also examine the current state on a schedule.
- An HTTP stream that sends nothing for 5 minutes is opened again.
- SIGTERM stops the server. The active run comes to its end. A second SIGTERM stops `unop listen` immediately.

## Send the events of a run to a server

For each selected event of a run, `unop` calls one tool of your MCP server, or sends it one custom notification.

```toml
events = ["mcp"]                  # in the workflow, workspace.toml, or the operator policy

[plugins.mcp.servers.log]
url = "https://mcp.example.com/mcp"
headers = { Authorization = "Bearer ${LOG_TOKEN}" }

[plugins.mcp.sink]
server = "log"                    # a name from [plugins.mcp.servers] or from the config file
tool = "record_event"             # or: notification = "notifications/acme/run"
events = ["approval.requested", "step.failed", "run.FAILED", "control.kill"]   # this is the default
```

- Set `tool` or `notification`, not both. Use `tool` if you can: each MCP server knows tool calls, and a tool gives an answer.
- `notification` sends a JSON-RPC notification with the method that you name. The protocol defines no such notification from
  a client. Only a server that knows this method can use it, and other servers ignore or refuse it. A notification has no
  answer, thus `unop` cannot see that an event was lost. It sees only that the server does not answer at all.
- `notification` must be a custom name. The names of the protocol and its extensions are refused.
- The arguments of the tool, or the params of the notification, are `{event, seq, run_id, workflow, step, approval, error, at, action}`. `action` is the operation with its
  target. The arguments of a request are not sent. Secrets are removed before the call.
- An event can arrive two times. Use `run_id` and `seq` to find that.
- `events` also accepts each event type of the journal, such as `run.SUCCEEDED`, and `*` patterns, such as `run.*`.
- A failure never changes the run. The sink stops for this command with a warning. The next `unop resume` of the run
  continues with the same event.
- You select the tool in `sink`. It does not have to be in `tools`, and it does not ask for an approval.
