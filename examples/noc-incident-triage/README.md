# Triage of an incident

**Finds out if a web server is really down, and takes it out of the load balancer only after you say yes.**

## Try it in 15 seconds

In the directory of this repository, after `uv sync --all-packages`:

```bash
uv run unop check examples/noc-incident-triage/workflow.py --accept
uv run unop run examples/noc-incident-triage/workflow.py --dry-run --fixtures examples/noc-incident-triage/fixtures.json
```

The first command shows the plan. Answer `y` to accept this version. The dry run sends nothing. `fixtures.json` has the answers.

## Ask your AI to customize this

Open an assistant that can run commands on your computer in the folder of this repository, and say one sentence, with your own words:

```text
Copy examples/noc-incident-triage and change it for our web servers. Our alerts come from PRODUCT.
```

It works on a copy, checks it, tells you what it assumed, and stops. You accept the new version.

**For the assistant:** follow `AGENTS.md`. Keep the fixed list of server names, the approval before the change, and the undo `put_back`. The server names, the SSH jump host, and
the load balancer are values of the user: mark them with `TODO` if they are not known.

## What it does

An alert names a web server. The workflow reads the alert over HTTP and tests the server over SSH, from a jump host. If port 443 does not answer, it takes the
server out of the load balancer.

- **It asks first.** Each change waits for your approval.
- **It can go back.** `put_back` is the undo handler. If no active server is left, the step fails, and `unop` calls `put_back` immediately. Later, use
  `uv run unop rollback RUN_ID`.
- **The alert is data.** Only two fixed server names can get into a command. A different name stops the run.

## The real run

The real run needs your systems. First do the changes below.

```bash
uv run unop run examples/noc-incident-triage/workflow.py --var alert_id=1001
```

## For real use

- In `workflow.py`, change the three `base_url` values, the paths, the domain in the two commands, and the server names in `Alert`.
- Set `ALERTS_TOKEN` and `BALANCER_TOKEN` in the environment. SSH uses your SSH agent, and the host key must be in `known_hosts`.
- Accept the new version with the first command.

## Operator policy

`ping` and `nc` only read, but `unop` cannot know this. Without a policy, it asks for each of them. This policy permits these two commands without a question.
The change of the load balancer still asks.

```toml
# ~/.config/unop/policy.toml
[connections.alerts]
base_url = "https://alerts.example.com"
methods = ["GET"]
paths = ["/v1/alerts/*"]
secret_ref = "env://ALERTS_TOKEN"

[connections.bastion]
type = "ssh"
base_url = "ssh://ops@bastion.example.com"
methods = ["EXEC"]
paths = ["ping -c 3 *.example.com", "nc -z -w 5 *.example.com 443"]
gates = { EXEC = "allow" }

[connections.balancer]
base_url = "https://balancer.example.com"
methods = ["GET", "POST", "DELETE"]
paths = ["/v1/pools/web", "/v1/pools/web/drains", "/v1/pools/web/drains/*"]
secret_ref = "env://BALANCER_TOKEN"
```

This file is for all workflows of your user. With a `[connections]` table, `unop` refuses each connection that is not in it. It also does not ask you to accept
a new version of a workflow if the file has a rule for each of its connections.
