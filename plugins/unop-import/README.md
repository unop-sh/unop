# unop-import

Turn an exported workflow of a different product into a unop workflow. Export a unop workflow to a different format.

`unop-import` reads the file on your computer and sends nothing. It never starts code of the file.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
export HOME=$PWD
cat > orders.json <<'EOF'
{"name": "Big orders", "nodes": [
  {"name": "Webhook", "type": "n8n-nodes-base.webhook", "parameters": {"httpMethod": "POST", "path": "orders"}},
  {"name": "Over 1000?", "type": "n8n-nodes-base.if", "typeVersion": 2.2, "parameters": {"conditions": {"conditions": [
    {"leftValue": "={{ $json.body.total }}", "rightValue": 1000, "operator": {"type": "number", "operation": "gt"}}]}}},
  {"name": "Tell sales", "type": "n8n-nodes-base.slack", "parameters": {"channelId": "sales", "text": "=Big order: {{ $json.body.title }}"}}
], "connections": {
  "Webhook": {"main": [[{"node": "Over 1000?"}]]},
  "Over 1000?": {"main": [[{"node": "Tell sales"}], []]}
}}
EOF
unop-import orders.json --out .
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

You now have a complete workflow:

| File | What it has |
| --- | --- |
| `workflow.py` | One step for each node, in Python that you can read and change |
| `config.toml` | The name, the example event, and the `[[routes]]` for the branches |
| `packs/imported.toml` | The connections. A known product uses its preset of `unop-connectors` |
| `fixtures.json` | An example of each answer, for the dry run |
| `MIGRATION_REPORT.md` | What became of each node, and what you must do |

## Formats

```text
unop-import formats
```

| Name | The file |
| --- | --- |
| `n8n` | Workflow, or a list of workflows, as JSON |
| `make` | Blueprint of a scenario |
| `zapier` | Export of the Zaps of a team |
| `power-automate` | Definition of a flow, or of an Azure Logic App |
| `jira` | Export of Jira Automation rules |
| `zendesk` | Triggers and automations, as the API gives them |
| `datadog` | Workflow Automation, as JSON |
| `github-actions` | Workflow file |
| `gitlab-ci` | `.gitlab-ci.yml` |
| `argo` | `Workflow`, `WorkflowTemplate`, or `CronWorkflow` |
| `aws-step-functions` | State machine in the Amazon States Language |
| `postman` | Collection v2.1 |

`unop-import` finds the format. `--from NAME` selects it.

```text
unop-import FILE_OR_FOLDER --out FOLDER [--from auto] [--check] [--dry-run] [--pack-out packs/imported.toml]
```

A folder gives one new folder for each workflow. `--check` and `--dry-run` start `unop` for each one. Only you can accept a workflow: `unop-import` has no option for this. An existing file never changes.

## What it converts

- **Requests** become `ctx.request` with a named connection. Its `methods` and `paths` permit only what the source used.
- **Conditions and parallel branches** become `[[routes]]`.
- **Expressions** that name a value become `value(ctx, "step", "field")`.
- **Known nodes**, such as a Slack message or a Jira issue, become the request that this node sends, with its undo handler if one is known.
- **Models** become `ctx.agent.run`. **Manual gates** become `ctx.approve`. **Shell commands** become scripts in `unop-scripts/`, for `unop-ssh`.
- **Triggers** are off. `config.toml` has the lines to turn them on.

## What stays open

Code of the source, loops, and nodes that `unop-import` does not know are never dropped. Each one stays in the workflow as a step that asks `https://not-converted.invalid`. This address cannot exist, thus a real run stops there. The report has the original below **Manual Review Required**.

Each request that changes something, and has no known undo, gets an `@wf.undo` stub. Write it, or set `irreversible=True`.

A source can also mean something different:

- n8n and Make start a node one time for each item. A step of unop runs one time.
- A branch for errors goes into the report. In unop, a failed step stops the run and undoes its requests.

A dry run shows that the new workflow is complete and that its branches connect. It does not show that the result is the same as in the source. Compare one real case before you turn the source off.

## Secrets

`unop-import` never copies a secret. It replaces each one with a reference such as `env://SLACK_TOKEN`, and lists its place in the report. This includes tokens in headers, addresses, scripts, and code. A program cannot know each form of a secret: read the new files before you share them, and change each secret that the source had in plain text.

Each different login gets its own connection and its own reference, for example `env://API_TOKEN` and `env://API_TOKEN_2`. A connection has one login: if a request has two, the report names the one that is dropped.

## Export

```text
unop-import export workflow.py --to n8n --out workflow.json
```

| `--to` | The file |
| --- | --- |
| `bundle` | A `.zip` with the workflow, its packs, fixtures, and scripts, and a SHA-256 of each file. `unop-import FILE.zip --out FOLDER` checks and unpacks it |
| `n8n` | Workflow as JSON |
| `asl` | State machine for AWS Step Functions. Set the ARN of each connection |
| `github-actions` | Workflow with one job. It uses `curl` and `jq` |

The export reads `workflow.py` and never starts it. A step with Python that the format cannot show becomes a part that stops the run, and the command lists it. Undo handlers and approvals of unop have no equal in these formats, except the approval in `asl`. In `n8n`, each node runs one time, and n8n makes several items of an answer that is a list. The digest of a bundle shows a damaged file. It does not show who made it.
