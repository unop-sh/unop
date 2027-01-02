# unop

**Unopinionated workflow runtime for deterministic and agentic automation. You decide what it may touch.**

`unop` runs workflows as plain, readable Python files — whether they are **100% deterministic** (APIs, SSH, SQL, Kubernetes, S3, LDAP, SNMP, queues, webhooks, cron — no AI required), **hybrid** (deterministic steps + bounded model calls), or **written by an AI**. Before anything executes, `unop` shows every system the file can reach, pauses before every change, journals every call to SQLite for crash-safe replay and resume, and rolls back changes with `@wf.undo`.

```mermaid
flowchart LR
    A["You, or your AI"] -->|writes| W["workflow.py<br/>deterministic or agentic"]
    W --> U{{"unop<br/>plan, approval, journal, replay, undo"}}
    P["Your rules<br/>policy.toml"] --> U
    H["You<br/>browser or terminal"] <-->|"approve or deny"| U
    U --> S["HTTP, SSH, SQL, K8s, S3,<br/>queues, LDAP, SNMP, MCP, models"]
```

- **Deterministic first, AI completely optional.** Run standard IT, DevOps, data, and API workflows with zero LLM dependencies — or add model steps, tool calls, and RAG only where you actually want them.
- **Reads go through, changes ask first.** You see the exact action and whether it can be undone before it runs. Your own `policy.toml` can loosen or tighten any rule.
- **Crash-safe and reversible.** Every call is journaled locally to SQLite (or Postgres via `unop-postgres`) with tamper-evident hash chains, idempotent resume, replay/fork, and reverse-order `@wf.undo` rollback.
- **Secrets stay out of files and prompts.** Workflows reference secret names (`env://`, `file://`, `oauth://`, `vault://`). `unop` injects the value at request time; code and models never see it.
- **Unopinionated by design.** If it is not a core execution guarantee (policy, journal, approval gate, redaction, undo), it is an optional plugin. Core has **one dependency: `pydantic`**. All 47 official plugins are optional, enabled by default when installed, lazy-loaded, toggleable off at any scope, and overridable — including storage, approvals, secrets, and isolation — via plugins of your own.

**Install (v0.1.0 is live on PyPI):**

```bash
pip install unop                      # core runtime only (pydantic>=2)
pip install "unop-plugins[studio]"    # optional visual Studio & web UI
pip install "unop-plugins[import]"    # optional importer (n8n, Zapier, Make, Jira, GitHub Actions, +7)
pip install "unop-plugins[all]"       # all 47 official plugins with their libraries
```

Or run straight from a clone with all 47 official plugins (`uv sync --all-packages`). Tested on Linux and macOS; core tests also run on Windows in CI.

**Pick your level:** [1. Let your AI do it](#level-1-let-your-ai-do-it) · [2. Hands on](#level-2-hands-on) · [3. Teams and hardening](#level-3-teams-and-hardening)

## Level 1: let your AI do it

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), [Git](https://git-scm.com/downloads), and an assistant that can run commands on your computer, such as Claude Code, Codex, or
Cursor. Fill in the blank and paste this:

```text
Clone https://github.com/unop-sh/unop, install it with uv sync --all-packages,
run uv run unop skills install --global, and build a unop workflow for
<paste URL, PDF, Word doc, folder, or task in plain English>.
```

Your AI reads the source, writes the workflow, checks it, tells you what it assumed, and stops. The rest is up to you:

1. **Read the plan and answer `y`.** Your AI gives you the command. This step happens in a terminal, and the instructions tell your AI to leave it to you.
2. **Do a dry run in Studio.** Start `uv run unop-studio --root ~/unop-workflows`, open the address it prints, and choose **Dry run**. You see every step with example answers. Nothing is sent.
3. **Run it, then approve or roll back.** The run stops before each change. Choose **Approve** or **Deny**. If you change your mind later, **Rollback** undoes what can be undone.

Already did the task once in a chat? Say this in the same chat: "Build a unop workflow for what we did here."

### Try it without an AI

No key, no account. The example uses a mock model.

```bash
git clone https://github.com/unop-sh/unop && cd unop && uv sync --all-packages
```

```bash
uv run unop check examples/01_hello_mock.py --accept
```

```bash
uv run unop-studio --root examples
```

Open the address it prints and sign in with the token from `~/.config/unop/daemon.token`. In *Overview*, choose **Run** next to `hello-mock`, then **Approve**. To take it back, open the run and
choose **Rollback**.

<details>
<summary><b>About the five skills for AI assistants</b></summary>

`unop skills install` copies them as ordinary `<name>/SKILL.md` folders. It never replaces a file that differs unless you add `--force`.

| Command | Goes to |
| --- | --- |
| `unop skills install` | `.agents/skills` in the current folder |
| `unop skills install --global` | `~/.agents/skills`, a shared location that Codex and others read |
| `unop skills install --dir ~/.claude/skills` | Any folder you name. This one is for Claude Code |

| Skill | What your assistant learns |
| --- | --- |
| `unop-from-docs` | Turn a web page, PDF, Word file, runbook, or folder into a workflow |
| `unop-connect` | Connect a product or protocol with the narrowest access that works |
| `unop-find-or-build` | Reuse a workflow you already have, or build and prove a new one |
| `unop-plugin-author` | Write and test a plugin |
| `unop-workspace-docs` | Generate documentation pages for your workflows |

Without an install, an assistant can read each one with `unop skills <name>`.

</details>

## Level 2: hands on

From the repository folder, after `uv sync --all-packages`:

```bash
source .venv/bin/activate && mkdir -p ~/unop-workflows && cd ~/unop-workflows
```

```bash
unop init payment --template quorum-approval
```

```bash
unop check payment/workflow.py --accept
```

```bash
unop run payment/workflow.py --dry-run --fixtures payment/fixtures.json
```

`check` reads the file without running it and prints what it can do. This is part of the output:

```text
Requests
  check    GET   https://payments.example.com/v1/payments/...          ALLOW  -
  release  POST  https://payments.example.com/v1/payments/.../release  ASK    IRREVERSIBLE
```

A step and its undo are two functions:

```python
@wf.undo("delete_note")
async def delete_note(ctx, data):
    await ctx.request("tickets", "DELETE", f"/v1/notes/{data['id']}")

@wf.step("add_note")
async def add_note(ctx):
    reply = await ctx.request("tickets", "POST", "/v1/notes", undo="delete_note", json={"text": "Checked"})
    return reply.body
```

`unop init --list-templates` shows seven starting points. `unop docs ssh`, `unop docs sql`, and so on give you a working start for each plugin.

**Connection packs.** `unop-connectors` has ready-made connections for 46 products, including GitHub, Slack, Jira, Salesforce, ServiceNow, and Stripe. Add one line, `packs = ["pack:github"]`, and
you get the address, methods, and paths. A pack is data: it cannot widen your rules. `unop-connectors list` shows them all.

**Coming from another tool?** `unop-import` reads exports from 12 formats: n8n, Zapier, Make, Jira, Power Automate, GitHub Actions, GitLab CI, Argo, AWS Step Functions, Datadog, Zendesk, and Postman.

```bash
unop-import my-export.json --out my-workflow
```

You get a workflow and a `MIGRATION_REPORT.md` that lists every part a person still has to finish. In real workflows that is often more than half, so treat it as a head start and not a finished
migration. It also works the other way: `unop-import export` writes n8n, AWS Step Functions, and GitHub Actions files.

## Level 3: teams and hardening

**Rules only get stricter.** Each layer can take plugins away with `allowed_plugins` and `denied_plugins`, and none can give one back:

```mermaid
flowchart LR
    O["Operator<br/>policy.toml"] --> W["Workspace<br/>workspace.toml"] --> C["Workflow folder<br/>config.toml"] --> T["Workflow file<br/>[tool.unop]"]
```

```toml
# ~/.config/unop/policy.toml
allowed_plugins = ["connection:ssh", "connection:postgres", "runner:*"]
denied_plugins = ["runner:acp"]

[plugin_overrides]
"connection:ssh" = "my_ssh:CustomSsh"
```

`[plugin_overrides]` picks your plugin when two provide the same ID. Only the operator can set it.

| You need | Use |
| --- | --- |
| Outgoing traffic through the company proxy (HTTP `CONNECT`) | `proxy_url` in the operator policy: [security model](docs/security-model.md#a-proxy-of-your-company) |
| Two of three people to approve | [Recipe for multi-person approval](docs/multi-human-approvals.md) |
| One console for many servers, or a hub of hubs | [Hub and nodes](docs/enterprise-hub-node.md). Nodes can connect outward and open no port |
| Metrics | `GET /metrics` in Prometheus format, from the [daemon](plugins/unop-daemon/README.md) and the [hub](plugins/unop-hub/README.md) |
| Workflow code in a container, without network or secrets | `unop run FILE --isolate`, with [unop-container](plugins/unop-container/README.md) |
| The journal in PostgreSQL, with several workers | [unop-postgres](plugins/unop-postgres/README.md) |
| Your own connection, approval method, secret store, or storage | [Write a plugin](docs/plugin-authoring.md): two files and one test |

## Interfaces at a glance

They all work on the same files, and the same policy applies in each.

| Interface | Start it with | Good for |
| --- | --- | --- |
| **CLI** | `unop` | Everything, including scripts and CI |
| **Visual studio** | `unop-studio --root DIR` | A workflow as a graph in the browser. Edits go back to your files |
| **Daemon** | `unop-daemon --root DIR` | Web page, webhooks, and an HTTP API with an OpenAPI description |
| **Fleet console** | `unop-hub` | Runs, approvals, and an emergency stop across many servers |
| **Terminal view** | `unop-tui` | Live runs and approvals without a browser |
| **Importer** | `unop-import FILE --out DIR` | Workflows from other products, and back |

## What you can build

Each example and template here comes with a dry run that sends nothing.

| Work | Start from | Where a person decides |
| --- | --- | --- |
| **IT and SRE** | [Incident triage](examples/noc-incident-triage): read an alert, test the server over SSH, take it out of the load balancer | Before the change, which has an undo |
| | [A release with parallel checks](examples/parallel-release-check) | Before the release. A rollback removes it |
| **Finance** | [A refund with a limit](examples/bounded-refund-approval) | Before money moves. The limit is in the code |
| **Marketing** | Template `webhook-llm`: a form comes in, a model without tools sorts it, a lead is created | Before the lead is created |
| **Office** | Template `mail-intake`: summarize the oldest unread mail, then move it | Before the move |
| | [A digest of alerts](examples/webhook-ops-digest): a model writes one mail to one fixed address | Before the mail is sent |
| **Agents** | `unop docs mcp`, `unop docs a2a`, `unop docs acp`: tools, remote agents, and a coding agent behind the same rules | Before each change that goes through `unop` |

## Guides

| Guide | For |
| --- | --- |
| [3 ways in](docs/getting-started.md) | **Start here.** With your AI, from a template, or straight to production parts |
| [How unop works](docs/how-unop-works.md) | The plan, acceptance, approvals, and undo in plain words |
| [Quickstart](docs/novice-quickstart.md) | One file and one real model, in about 5 minutes |
| [Documents, spreadsheets, and reports](docs/non-it-guide.md) | Work without servers |
| [Knowledge and RAG](docs/rag-and-knowledge.md) | Answers from your own files, with sources |
| [Operations cookbook](docs/it-noc-cookbook.md) | Webhooks, SSH, Vault, codewords, undo, and log export |
| [Two of three people must approve](docs/multi-human-approvals.md) | A page, three people, and no hardware key |
| [Security model](docs/security-model.md) | What `unop` enforces, and what it does not |
| [Write a plugin](docs/plugin-authoring.md) | Two files and one test |
| [Change the web pages](docs/ui-customization.md) | Colors, fonts, pages, and new tabs, without a build step |
| [Many servers](docs/enterprise-hub-node.md) | Hub, nodes, emergency stop, and queries |

## Core and the 47 official plugins

**Core** is the package `unop`: the workflow decorators, policy, SQLite journal, CLI, hooks, HTTP connections, `env://` and `file://` secrets, OAuth sign-in, terminal approval, and a mock model.
**Everything else is a separate package**, and you need none of them to start.

| Group | For |
| --- | --- |
| [Models](plugins/README.md#models) | Model providers, local models, a router, and agent harnesses |
| [Protocols](plugins/README.md#protocols) | SSH, Kubernetes, SQL, LDAP, SNMP, syslog, S3, vector search, message queues, mail, MCP, A2A, and schedules |
| [Auth & Secrets](plugins/README.md#auth--secrets) | Vault, OAuth addresses, and users with roles |
| [Approvals](plugins/README.md#approvals) | Codewords, security keys, Touch ID, policy engines, and combinations |
| [Governance & Isolation](plugins/README.md#governance--isolation) | Containers, agent folders, signed receipts, and traces |
| [Storage & Scale](plugins/README.md#storage--scale) | A journal in Postgres with workers, and the hub |
| [Surfaces & UI](plugins/README.md#surfaces--ui) | Web pages, the API, the studio, the terminal view, static pages, and the importer |

[plugins/README.md](plugins/README.md) lists what each one provides and how far it was tested. `unop plugin add <git-url>` installs a plugin from Git.

## Command reference

<details>
<summary><b>All 22 commands and the exit codes</b></summary>

| Command | Use |
| --- | --- |
| `unop init NAME` | Create a workflow folder. `NAME.py` creates one file. `--template` and `--list-templates` give you a start |
| `unop check FILE` | Print the plan without running the workflow. `--accept` also accepts this version |
| `unop run FILE` | Run it. `--dry-run` sends nothing, `--fixtures FILE` gives the example answers, and `--isolate` uses a container |
| `unop listen FILE` | Start a run for each event of the trigger |
| `unop approve ID` | Approve a waiting action, or refuse it with `--deny`. Then use `unop resume` |
| `unop resume RUN_ID` | Continue a suspended, paused, or crashed run. `--settle CALL_ID=applied` or `=failed` records what you found out about a call that cannot be repeated |
| `unop replay RUN_ID` | Show the recorded result. `--mode verify` compares the code with the record, and `--mode fork` starts a new run from a step |
| `unop rollback RUN_ID` | Undo the applied calls, newest first |
| `unop runs` | List runs. `--json` adds times, tokens, and models |
| `unop logs RUN_ID` | Print the events of a run. `-f` follows, and `--jsonl` is for other programs |
| `unop verify-log [RUN_ID]` | Check the journal against its hash chain, to find changed or deleted rows |
| `unop steer RUN_ID TEXT` | Give an instruction to the next agent call of a run |
| `unop pause RUN_ID` | Stop a run after the calls that were already sent |
| `unop kill RUN_ID` | Stop a run. `unop kill --all` stops every run and blocks new ones |
| `unop rearm` | Allow runs again after `kill --all` |
| `unop journal archive\|prune` | Archive finished runs, or delete old ones. Nothing is deleted unless you run this |
| `unop oauth login\|status\|revoke\|presets` | Sign in to a service in the browser |
| `unop plugin list\|add\|update\|remove` | Manage plugins from Git |
| `unop alias NAME` | Create a second name for the program |
| `unop docs TOPIC` | Offline help. Without a topic, list them |
| `unop schema NAME` | Print a JSON Schema: `config`, `connections`, or `policy` |
| `unop skills [NAME]` | List or print the skills. `unop skills install` copies them for your assistant |

`unop NAME` also starts the program `unop-NAME` of an installed plugin, for example `unop eject`.

| Exit code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | The run or command failed, or `unop check` found a problem |
| 2 | Wrong command line |
| 75 | An approval is needed: `unop approve ID`, then `unop resume RUN_ID` |
| 77 | A person must accept this version of the workflow |
| 127 | The operator allows only a different program name (`cli_name`) |

</details>

## Tests

```bash
uv sync --all-packages
```

```bash
uv run pytest -q
```

This runs the tests of core and of every plugin, and needs no key. For one package, give its folder: `uv run pytest -q core/tests`. GitHub Actions is set up for Linux, macOS, and a subset of the core tests on
Windows: [ci.yml](.github/workflows/ci.yml).

## License

[Apache 2.0](LICENSE). Copyright 2026 unop-sh.
