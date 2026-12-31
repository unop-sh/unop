"""Cheat sheets for 'unop docs <topic>', the README of each installed plugin, and the built-in skills."""

import ast
from importlib import metadata
from pathlib import Path

from . import install

SKILLS = Path(__file__).parent / "skills"
TEMPLATES = Path(__file__).parent / "templates"


def skills() -> dict[str, Path]:
    return {path.parent.name: path for path in sorted(SKILLS.glob("*/SKILL.md"))}


def templates() -> dict[str, Path]:
    """The folders of 'unop init --template', minimal first."""
    return {path.parent.name: path.parent for path in sorted(TEMPLATES.glob("*/workflow.py"), key=lambda path: (path.parent.name != "minimal", path))}


def summary(folder: Path) -> str:
    """The first line of the docstring of a template."""
    return (ast.get_docstring(ast.parse((folder / "workflow.py").read_text(encoding="utf-8"))) or "").partition("\n")[0]


def topics() -> dict[str, str]:
    """TOPICS, and the README of each installed package unop-<name> or plugin by its name. A topic of unop wins."""
    readme = {str(dist.name).removeprefix("unop-"): str(dist.metadata.json.get("description") or "")
              for dist in metadata.distributions() if str(dist.name).startswith("unop-")}
    provided = [(row["name"], row["provides"]) for row in install.packages()]
    for row in install.listing():
        path = install.root() / row["name"] / "README.md"
        readme[row["name"].removeprefix("unop-")] = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        provided.append((row["name"], row["provides"]))
    ids = {id.partition(":")[2]: readme.get(name.removeprefix("unop-"), "") for name, plugins in provided for id in plugins}
    return {name: text.rstrip() + "\n" for name, text in ({**ids, **readme}).items() if text.strip()} | TOPICS


TOPICS = {
    "workflow": """\
A workflow is one Python file with a PEP 723 block and a [tool.unop] table.

  wf = Workflow()
  @wf.step("fetch_ticket")            step(ctx, *args). The output must be JSON or have a type annotation.
  @wf.undo("delete_ticket")           undo(ctx, data). data is the response body or the record_undo data.
  @wf.tool(risk="mutate", undo=...)   tool(tool_ctx, **args). An agent can call it.
                                      tool_ctx has call_id and record_undo(data), and no request. For a request, let the model
                                      return its decision, and use ctx.request in the step after ctx.agent.run.
  @wf.main                            optional: async def main(ctx). It calls 'await step(ctx, ...)'.
                                      Without it, steps run in definition order.
                                      Then a step gets only ctx, and ctx.output("fetch_ticket") is the output of an earlier step, as JSON.

  ctx.request(connection, method, path, undo=..., json=..., query=...)
  ctx.agent.run(prompt, output_type=..., tools=[...])
  await ctx.approve("Restart web-1?")    ask the operator. True: granted. False: denied or expired. See 'unop docs approval'
  unop init name.py                   create one file. --template NAME starts from a template, --list-templates shows them
  unop check name.py --accept         read the plan and accept this version, without a run. Use it before a daemon or a trigger
  unop run name.py --var team=ops     set ctx.vars["team"]. --vars FILE reads a JSON object
  unop listen name.py                 start a run for each event of the manifest trigger

  ctx.read(path)  (only below the workflow directory)  ctx.now()  (a float: seconds since 1970, UTC)  ctx.vars  ctx.output(step)  ctx.output_path(name)
  Of these calls, await only ctx.request, ctx.approve, and ctx.agent.run. ctx.read returns bytes: json.loads(ctx.read("rows.json"))
  ctx.config["custom"]  ctx.config["plugins"]    the [custom.*] and [plugins.*] tables of this workflow

Steps at the same time, with their results, in main (without main: 'unop docs flow'):

  mail, post = await asyncio.gather(write_mail(ctx, brief), write_post(ctx, brief))
  return await send(ctx, mail, post)

A step runs again from its start after a suspension. Use ctx for all I/O, time, and files. Do not use random values.
@wf.step("x", retries=2, backoff_s=1.0) waits 1 s, then 2 s, before the next attempt.

You do not need more for one file. More topics: agents (agent folders), hooks, flow (routes, subflows, workspace file).
""",
    "connections": """\
  [tool.unop.connections.api]
  base_url = "https://api.example.com"
  methods = ["GET", "POST"]
  paths = ["/v1/*"]
  secret_ref = "env://API_TOKEN"      or file:///path, oauth://PROFILE, or a plugin scheme. unop sends it as a Bearer token.
                                      A value with a space, such as "Basic abc=", goes in the header without a change.
  secret_header = "X-Api-Key"         optional: send the value in this header. The operator policy must have the same key.
  expect_content_type = "application/json"    optional: a 2xx answer with a body of a different type, such as an HTML page of a system
                                      that sleeps, is an error. A mutation then has an unknown effect. The operator can set it too.
                                      A 2xx answer of more than 10 MiB is the same error: ask for less, for example with a limit.
  headers = { X-Api-Version = "2" }   optional: fixed headers without a secret. An operator rule must have the same ones.
  type = "http"                       the default. type = "ssh" uses the plugin connection:ssh.

For a plugin type, base_url is scheme://authority, methods are operations, and paths are operands:
  type = "ssh"   base_url = "ssh://ops@host"   methods = ["EXEC"]   paths = ["systemctl status *"]

  reply = await ctx.request("server", "EXEC", "systemctl status nginx", irreversible=True)
  reply.body                          {"exit_code": 0, "stdout": "...", "stderr": ""}. A different exit code is an answer, not an error

'unop docs <plugin>' shows the operations, arguments, and settings of an installed plugin: 'unop docs ssh', 'unop docs mail'.
unop cannot know that a command only reads: EXEC needs undo= or irreversible=True, and asks. gates apply to a connection.
Thus use two connections to the same server: one for commands that read, with gates = { EXEC = "allow" } in the operator policy, and one for changes.

unop resolves DNS one time, blocks non-public addresses, and does not follow redirects.
unop sends an Idempotency-Key with each request. If a result is unknown, 'unop resume' repeats the request with
the same key. The server must support this key. If it does not, the request can apply two times.
To connect a system that you do not know, read 'unop skills unop-connect'.
To share connections between workflows, read 'unop docs packs'.
""",
    "packs": """\
A connection pack is a TOML file with [connections.*] tables that several workflows share.

  # packs/shared.toml
  [connections.tickets]
  base_url = "https://api.example.com"
  methods = ["GET", "POST"]
  paths = ["/v1/tickets", "/v1/tickets/*"]
  secret_ref = "env://TICKETS_TOKEN"
  headers = { X-Api-Version = "2" }

  # config.toml of a workflow. Write packs above the first [table]
  packs = ["../packs/shared.toml", "pack:NAME"]    a file, relative to this one, or a pack of an installed plugin

  [connections.tickets]               optional: change some keys of a connection for this workflow only
  use = "tickets"
  headers = { X-Api-Version = "1" }

  [connections.archive]               or give it one more name
  use = "tickets"
  paths = ["/v1/archive/*"]

The packs key is also permitted in the manifest of workflow.py, in workspace.toml, and in a pack.
headers and gates merge. Each other key replaces the value of the pack. A connection with the name of the pack needs use.

A pack is data, and it adds no authority. The operator policy, the gates, and 'unop check' treat its connections as your own.
- A file must be below the directory of workspace.toml, or of the workflow if there is no workspace.toml. A link cannot leave it.
- A pack can have only connections, packs, and description. A cycle is an error.
- allow_private_network, allow_insecure_*, and tls in a pack have no effect, and 'unop check' names them. Only the operator can set them.
- A change of a pack is a change of each workflow that uses it: unop asks for a new acceptance, if your operator rules do not cover it.
- packs in workspace.toml: the pack is also the limit. A workflow can change headers, and make methods and paths smaller.
  For a different base_url, name the pack in config.toml.
- A base_url with {placeholder} is incomplete. Set your own with use.

The package unop-connectors has packs for known products.
""",
    "oauth": """\
Use this for a service that gives access by a browser login and not by a fixed token.

1. Register an application with the provider. Its page gives a client ID, and for some providers a client secret.
   Callback address: http://127.0.0.1/callback, or a fixed one, such as http://localhost:8765/callback, with --redirect.
2. In a terminal, a person logs in:

  unop oauth login work --auth-url URL --token-url URL --client-id ID --client-secret-ref env://CLIENT_SECRET \\
      --scope "read" --origin https://api.example.com
  unop oauth presets                                     addresses of known providers, from the package unop-oauth-presets
  unop oauth login work --preset NAME --client-id ID     with such an address
  unop oauth status                                      profiles, end of the token, scopes. No token
  unop oauth revoke work                                 delete the tokens

3. In the connection: secret_ref = "oauth://work"

The login uses the authorization code flow with PKCE (S256). The tokens are in ~/.config/unop/oauth/<profile>.json with mode 0600, not encrypted.
A run gets the access token only, and only for the origin that the policy binds to it. --origin restricts the profile also for each workflow.
unop renews the token before it expires, if the provider gave a refresh token. Some providers need --client-auth basic.
""",
    "policy": """\
Operator files: ~/.config/unop/policy.toml and /etc/unop/policy.toml. A request must pass all layers.

  [connections.api]
  base_url = "https://api.example.com"
  methods = ["GET", "POST"]
  paths = ["/v1/*"]
  secret_ref = "env://API_TOKEN"
  gates = { POST = "allow" }          default: reads allow, mutations ask
  allow_private_network = false
  allow_insecure_http = false         true: send the secret over http to a different computer

Top-level keys: tools, budget.max_tool_calls, budget.max_seconds, require_strict_outputs.
In paths and tools, * matches all characters, also /. "/v1/items/*" permits "/v1/items/1/delete". Write one pattern for each address.
gates apply to a connection and a method, not to a path. The approval of a call includes its undo handler. If a gate permits the call without a
question, a request of its undo with the gate "ask" asks, and fails without a terminal. 'unop check' shows this case.
An unknown key denies all requests. Put your own tables under [custom.*] or [plugins.*].

  [limits]
  approval_ttl_s = 86400              life of an approval
  request_timeout_s = 30              maximum duration of one request
  max_hook_depth = 2                  maximum number of hooks that start each other

These are the defaults. An operator file can set any value. A workflow can only make a limit smaller.

approval = "<name>"            a plugin asks for each approval. Then 'unop approve' cannot grant.
events = ["<name>"]            a plugin gets each journal event.
executor = "<name>"            a plugin runs the code of each workflow in a box. See 'unop docs cli'.
storage = "<name>"             a plugin keeps the journal, for example in a database. Default: SQLite in .runtime/.

proxy_url = "http://proxy.example.com:3128"      a CONNECT proxy for HTTP connections, for plugins that use the same driver, and for OAuth tokens
proxy_auth_ref = "env://PROXY_LOGIN"             user:password, or a complete value such as "Bearer TOKEN". It goes to the proxy without TLS
no_proxy = [".corp.example.com", "10.0.0.0/8"]   a host, .suffix for all names below it, or a network for addresses. This computer never uses the proxy
  Only an operator file can set these. Write them above the first [table]. unop ignores HTTP_PROXY and HTTPS_PROXY. 'unop check' shows the proxy.

allowed_plugins = ["connection:ssh", "runner:*"]    only these plugins can load. Default: all. A workflow can have the same key
denied_plugins = ["trigger:*"]                      these cannot load. See 'unop docs plugins'

cli_name = "<name>"            only this program name starts the command line. Make it with 'unop alias'. It is not an access control.
If the operator file has [plugins.<name>], the table of the author does not apply.

  [retention]                         only in an operator file. Only 'unop journal archive' and 'unop journal prune' use it
  hot_days = 90                       age of a finished run that prune deletes. 0: no limit
  max_hot_bytes = 5368709120          prune deletes the oldest finished runs above this size. 0: no limit
  compression = "gzip"                none, gzip, xz, or a plugin compress:<name>
  archive_dir = ".runtime/archive"    place of the archives
  archive = "<name>"                  optional. A plugin copies each archive to a different storage

If no operator rule covers the workflow, unop shows the plan and asks one time for each version of the code.
Accepted code is trusted Python. unop controls only ctx.request and agent tools.
To contain the code too, use unop run --isolate.
""",
    "approval": """\
A mutation asks for approval. 'unop runs' counts the open approvals of a run, and 'unop resume <run_id>' prints their IDs. With a terminal, unop asks immediately. Without a terminal, the exit code is 75.

  unop approve <approval_id> [--deny]    records the decision. It does not run the workflow.
  unop resume <run_id>                   continues the run.

If the operator policy combines gates (approval = "compose", package unop-gates), each answer is recorded for its gate and its person:

  unop approve <approval_id>                 your answer in the gate terminal
  unop approve <approval_id> --gate fido2    this gate asks for its proof now
  unop approve <approval_id> --deny          stops the action. With --gate terminal, it is only your answer in that gate

The output shows the progress, for example "1 of 2 distinct principals approved: uid:501". A resume does not ask an answered gate again.
One person does not count two times in a quorum.

Two of three persons on a web page, without hardware keys (packages unop-gates, unop-daemon, and unop-access):

  ~/.config/unop/policy.toml    approval = "compose"
                                [plugins.compose]
                                quorum = { required = 2, drivers = ["terminal", "terminal", "terminal"] }
                                trust_as = true    # the persons whom the server signs in are different persons
  ~/.config/unop/daemon.toml    [users.alice]      # one table for each person
                                token_ref = "file:///home/ops/.config/unop/alice.token"
                                role = "approver"  # operator starts runs. viewer only reads

Then start unop-daemon. Each person signs in on the page. One denial stops the action. docs/multi-human-approvals.md has all commands.

An approval is valid for one exact action and for 24 hours, or limits.approval_ttl_s. A denial stops the step.
Exit 77: the workflow code is not accepted. The message has the command that accepts it.

A step can also ask a question of its own:

  if not await ctx.approve("The disk is 91% full. Continue?"):
      return "stopped"

Use it for a decision that is not a request ("ask the team lead first"). A mutation needs no such question: unop asks for it.

True: granted. False: denied or expired. The answer stays the same after a resume, in a replay, and for a retry of the step.
A grant permits no request: each request still needs its own approval. After a grant, a retry of the step asks again.
ctx.approve(reason, driver="codeword") also asks this installed approval plugin, after the gates of the operator. Its settings come only from
an operator file. Then only 'unop resume' in a terminal can grant. 'unop approve <approval_id> --deny' can always deny.
The question does not count for max_tool_calls and starts no hook. An undo handler cannot use it.
""",
    "cli": """\
  unop check <file> [--accept] [--json]      the plan. It does not execute the workflow
  unop run <file> [--vars FILE] [--json]     run it. Exit codes: 0, 1 failed, 75 approval needed, 77 acceptance needed,
                                             2 wrong command line, 127 only the program name of cli_name is permitted
  unop run <file> --dry-run [--fixtures F]   show each step, policy decision, and approval. No request goes out

  unop run <file> --isolate                  run the workflow code without network and secrets, in the box of an
                                             executor plugin such as unop-container
  unop <name> ...                            start the program unop-<name> of an installed plugin
  unop skills [<name>]                       list the built-in skills for AI assistants, or print one
  unop skills install [--global | --dir D]   copy all of them to .agents/skills, to ~/.agents/skills, or to D.
                                             A file that exists stays: --force replaces it

A webhook: unop-daemon starts the workflow for a signed POST /hooks/<name>. It is off without this table, and each
version needs 'unop check --accept', also if the operator policy covers its connections. The JSON body is ctx.vars["event"].


  [tool.unop.webhook]                        in config.toml: [webhook]
  enabled = true
  secret_ref = "env://WEBHOOK_SECRET"        HMAC-SHA256 key, for example from 'openssl rand -hex 32'. The daemon reads the variable
                                             of its own start. The plan shows the name only
  name = "disk-alert"                        optional. Default: the workflow name

A signed test request. The signature is the HMAC-SHA256 of TIMESTAMP.BODY, and each one is accepted one time:

  BODY='{"disk": "sda"}'; T=$(date +%s)
  SIG=$(printf '%s.%s' "$T" "$BODY" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | sed 's/^.* //')
  curl http://127.0.0.1:7070/hooks/disk-alert -H "X-Unop-Timestamp: $T" -H "X-Unop-Signature: sha256=$SIG" -d "$BODY"

An isolated run refuses command hooks, workflow hooks, and [plugins.*] tables of the author. 'unop check --isolate
--accept' accepts a version for isolated runs only. A resume, replay, or rollback uses the same executor.

A dry run executes the Python code of the workflow, so the version must be accepted. It uses no journal, no
secret, no hook, and no plugin. It refuses network connections, new processes, and file changes outside a
temporary directory. This guard is for mistakes. It is not a sandbox for hostile code.

A mutation shows WOULD_SEND, and a gate shows WOULD_ASK and then continues as approved. Without a
fixture, a request or a tool gives an empty answer, and a model gives an example of its output type. A fixtures file is a JSON object. The first match wins:

  {
    "GET https://api.example.com/v1/items*": {"status": 200, "body": [{"id": 1}]},
    "POST https://api.example.com/*": [{"status": 500}, {"body": {"id": 2}}],
    "tool create_ticket": {"body": {"id": "T-1"}},
    "agent triage": {"output": {"severity": "high"}, "calls": [{"tool": "create_ticket", "args": {}}]}
  }

On a terminal, run, resume, rollback, and logs print one line for each event that fits the width, below a header with the step and the
address of the system. They shorten long paths and IDs with …, and leave out no event. A pipe, --json, and --jsonl get the complete text.

  --verbose, -v                              complete addresses and IDs, also on a terminal
  UNOP_TERM=plain                            complete addresses and IDs, and no color
  NO_COLOR=1                                 no color. The lines still fit the width

CLICOLOR_FORCE=1 keeps colors in a pipe. --json has no color.
""",
    "replay": """\
  unop replay <run_id>                              return the output, or STALE and the changed component
  unop replay <run_id> --mode verify                run the code against the journal: MATCH or DIVERGED
  unop replay <run_id> --mode fork --from <step>    new run: keep the outputs before <step>, then run live
""",
    "logs": """\
  unop runs [--limit N] [--json]      the newest runs: ID, state, time, open approvals, workflow.
                                      DENIED or GRANTED: a person decided, and 'unop resume' continues the run
                                      --json: also duration_ms, wait_ms, exec_ms, input_tokens, output_tokens, reported_model.
                                      duration_ms = wait_ms (a person had to decide or to resume) + exec_ms
  unop logs <run_id>                  the events of a run, oldest first. Each event has a number: seq
  unop logs <run_id> -f               also wait for new events, until the run is SUCCEEDED, FAILED, or ROLLED_BACK
  unop logs <run_id> --after <seq>    only the events after this number
                                      The first line of a call has its arguments, shortened. --jsonl has all of them
  unop logs <run_id> -v               on a terminal, complete addresses and IDs. A pipe always gets them
  unop logs <run_id> --jsonl          one JSON object for each line, for jq and log collectors
  unop verify-log [run_id]            compare the journal with the hash chain of its events. Exit code 1: a row changed
  unop journal archive                copy the finished runs to one compressed file. It deletes nothing
  unop journal prune                  delete old finished runs. You cannot undo this: archive first

These commands read .runtime/journal.db. They need no daemon and no workflow file. Secrets are removed.
An event has only the digest of an answer (response_digest). To see an answer later, return it from the step: 'unop replay' prints the output of the run.
A dry run is not in the journal: its run_id is not in 'unop runs'.
""",
    "rollback": """\
  unop rollback <run_id>    execute the undo handlers, newest effect first, under the current policy
  unop pause <run_id>       start no new call. The state becomes PAUSED. 'unop resume' continues the run.
  unop kill <run_id>        stop a run. It does not undo.
  unop kill --all           stop all runs of this directory, and block new runs
  unop rearm                permit new runs again. It starts nothing.

A failed step undoes its own calls. The calls of earlier steps stay: 'unop rollback' undoes them. NEEDS_OPERATOR: a mutation has an unknown effect. ROLLBACK_FAILED: an undo failed.
Correct the cause and use 'unop rollback' again.

If unop cannot repeat a call (for example a mail), or if the server gives no clear answer again, look in the system yourself. Then record what you saw:

  unop resume <run_id> --settle <call_id>=applied    or =failed

A run that shows RUNNING although its process ended (a crash, a power loss): 'unop resume' continues it.
resume and rollback refuse a run if its journal does not agree with its hash chain ('unop verify-log').

--as NAME: a program that serves several people writes the name into the journal. Your system user is always there too.
""",
    "agents": """\
An agent folder gives context to each ctx.agent.run call. Select it in the manifest. The default is .agents, if it exists.
A plugin reads the files of the folder. Install the package unop-agentdir: its README lists the formats and the files.
Without a plugin, a workflow with an agent folder does not start. agent_dirs = [] uses no folder.

  agent_dirs = ["my-agent-folder"]    one or more folders. The later folder wins

  Instructions                        always in the context
  Rules                               in the context. A rule with paths: only if the step read a file that matches
  Skills                              ctx.agent.run(..., skills=["name"]). With tools=["skill"], the agent selects
  Agents                              ctx.agent.run(..., agent="name"). Its tools can only remove tools
  Commands                            ctx.agent.run(command="name", arguments="...")
  Hooks                               see 'unop docs hooks'
  MCP servers                         servers for the plugin unop-mcp. Tools: mcp__<server>__<tool>

  [models]
  fast = "model-name"                 the model for the name 'fast' in the folder

A folder never adds authority. Each tool, also 'skill', needs a rule in all layers that have a tools list.
A changed file needs a new acceptance if no operator rule covers the workflow, and makes a replay STALE.
'unop check' shows the items, and the files that unop does not use.
""",
    "hooks": """\
Put hooks in hooks.toml beside the workflow, in config.toml, or in the inline manifest.

  [[hooks]]
  on = "call.before"                  run.start run.end step.before step.after agent.before agent.after call.before call.after
                                      steer.received: refuses one directive, not the agent call
  match = "POST *"                    glob for '<OP> <target>', the tool name, the step ID, or the agent target
  command = ["./check.sh"]            or workflow = "other/workflow.py", or prompt = "Is this safe?"

The hook gets one JSON object on stdin. A .before hook or run.start refuses with exit code 2, or with
{"decision": "deny", "reason": "..."} on stdout. It also refuses if it fails, unless
on_fail = "continue". A hook cannot permit: policy and approval still apply. A failure of an .after hook is a warning. Hooks do not run for an undo.
A resume does not run a completed hook again.
""",
    "flow": """\
Routes, in routes.toml or the manifest, for a workflow without @wf.main:

  [[routes]]
  from = "classify"
  field = "severity"                  dotted path in the output
  equals = "low"                      or in, gt, lt, exists. Without field, the route always applies
  to = "end"                          a later step, or end

  to = ["check_a", "check_b"]         a list: one parallel branch for each step
  join = "all"                        or "any": the first branch that succeeds. unop undoes the others
  join_to = "report"                  a later step, or end. Default: the step after the last step of the branches

Without a route that matches, the next step runs.

Subflows, for a workflow with @wf.main:

  [subflows]
  notify = "subflows/notify/workflow.py"

  result = await ctx.subflow("notify", team="ops")

The steps are in the same run, and a rollback also undoes them. The parent and the subflow must both permit a request.
The [vars] of the subflow win, and the arguments of the call win over them.

workspace.toml in the nearest parent directory gives values and restrictions to all workflows below it. The narrower
file wins for values. agent_dirs in workspace.toml is relative to that file: all workflows can share one folder. The search stops at a Git repository root or at HOME.
""",
    "plugins": """\
  unop plugin list
  unop plugin add <git-url or path of a Git repository>[@REF][#subdirectory=PATH] [--ref REF]    clone it to ~/.config/unop/plugins/<name>/
  unop plugin update <name>
  unop plugin remove <name>

A plugin gets your full user rights, so unop asks first. add does not install Python dependencies of the plugin.

A package registers its classes in the entry-point group unop.plugins:

  [project.entry-points."unop.plugins"]
  "runner:example" = "unop_example:ExampleRunner"

A plugin in Git has a file plugin.toml with
[plugin] provides = ["runner:example"], entrypoint = "plugin:ExampleRunner".

  runner:<name>       runner = "<name>"
  connection:<type>   [connections.x] type = "<type>"
  secret:<scheme>     secret_ref = "<scheme>://..."
  tools:<set>         tools = ["<set>__<tool>"]
  session:<name>      session = "<name>"
  trigger:<name>      trigger = "<name>", then unop listen
  events:<name>       events = ["<name>"]
  approval:<name>     approval = "<name>", in the operator policy only. ctx.approve(reason, driver="<name>") adds it for one question
  executor:<name>     executor = "<name>", in the operator policy only, or unop run --isolate
  storage:<name>      storage = "<name>", in the operator policy only
  compress:<name>     compression = "<name>" in [retention] of the operator policy
  archive:<name>      archive = "<name>" in [retention] of the operator policy
  folder:<name>       agent_dirs = [...], or a folder .agents. Only one can be installed
  pack:<name>         packs = ["pack:<name>"]. A function without arguments that returns the tables of a pack
  oauth_presets:<name>    unop oauth login --preset NAME

[plugins.<name>] gives the constructor arguments. 'unop skills unop-plugin-author' has the rules.

Switch plugins off, in policy.toml, workspace.toml, config.toml, or [tool.unop]. Write the keys above the first [table]:

  denied_plugins = ["connection:ssh", "trigger:*"]     these cannot load
  allowed_plugins = ["connection:*", "runner:example"]          only these can load. [] permits none

Each file can only take away: a plugin loads only if no file denies it, and each file with allowed_plugins has it. unop does not import
a plugin that is off. 'unop check' names the file, and 'unop run' refuses. isolation:<name> is the same as executor:<name>.
The keys do not apply to the parts of unop (http, env, file, oauth, sqlite), and not to plugins of a server (access, ui).

Two installed plugins with the same ID stop a run. Only an operator file can select one, by its entry point:

  [plugin_overrides]
  "connection:ssh" = "my_ssh:CustomSsh"                an installed plugin must provide this entry point for this ID
""",
    "rag": """\
RAG: before a model answers, the workflow looks for the texts that belong to the question, and gives them to the model.
Each part is one request that a rule permits. It needs the package unop-vector, and one that provides connection:model-api. The store can be one SQLite file.

  [connections.embed]                      a server with /v1/embeddings
  type = "model-api"
  base_url = "http://127.0.0.1:11434"
  methods = ["POST"]
  paths = ["v1/embeddings"]

  [connections.kb]
  type = "vector"
  base_url = "sqlite://local"
  methods = ["SEARCH", "UPSERT", "DELETE"]
  paths = ["collection/public_handbook"]

Learn:
  made = await ctx.request("embed", "POST", "v1/embeddings", model=MODEL, input=texts)
  vectors = [row["embedding"] for row in made.body["data"]]
  items = [{"id": "handbook.md#0", "text": text, "metadata": {"source": "handbook.md"}}, ...]       one for each vector
  reply = await ctx.request("kb", "UPSERT", "collection/public_handbook", items=items, vectors=vectors, model=MODEL, undo="forget")
  ctx.record_undo(reply.call_id, reply.body["undo"])                    the handler "forget" gets it

Ask:
  found = await ctx.request("kb", "SEARCH", "collection/public_handbook", vector=vector, model=MODEL, limit=3, min_score=0.2)
  texts = [f"[{row['id']}] {row['text']}" for row in found.body["matches"]]
  answer = await ctx.agent.run(prompt, context=texts, output_type=Answer)

- Use one embedding model for a collection. The store refuses a different one.
- Put the texts in context=, and not in the prompt: they are data, not instructions.
- Let the answer name its sources, and compare them with the IDs of the search. No match: let the workflow say so, without a model.

The complete workflow with its undo handler and fixtures is in docs/rag-and-knowledge.md of the repository. The store: unop docs vector.
""",
}
