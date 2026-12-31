# A release with parallel checks

**Starts a release, checks three services at the same time, and lets you take the release back with one command.**

## Try it in 15 seconds

In the directory of this repository, after `uv sync --all-packages`:

```bash
uv run unop check examples/parallel-release-check/workflow.py --accept
uv run unop run examples/parallel-release-check/workflow.py --dry-run --fixtures examples/parallel-release-check/fixtures.json
```

The first command shows the plan. Answer `y` to accept this version. The dry run sends nothing. `fixtures.json` has the answers. Change `true` to `false` in that file to see a failure.

## Ask your AI to customize this

Open an assistant that can run commands on your computer in the folder of this repository, and say one sentence, with your own words:

```text
Copy examples/parallel-release-check and change it for our releases with PRODUCT.
```

It works on a copy, checks it, tells you what it assumed, and stops. You accept the new version.

**For the assistant:** follow `AGENTS.md`. Keep the check of the version, `join = "all"`, and the undo `remove_release`. The services and their health addresses are values of
the user: mark them with `TODO` if they are not known.

## What it does

The workflow starts a release. Then it checks three services at the same time. The `[[tool.unop.routes]]` table in `workflow.py` starts the three checks, and
`join = "all"` needs a good result from each of them.

If one check fails, the run stops with the state `FAILED` and exit code 1. The release stays in place until you use `unop rollback`: it calls `remove_release`,
the undo handler of the release. This is a separate command, thus you decide when to go back.

## The real run

The real run needs your systems. First do the changes below. A run ID can be used one time only.

```bash
uv run unop run examples/parallel-release-check/workflow.py --run-id release-1 --var version=1.4.0
```

If the run failed, remove the release:

```bash
uv run unop rollback release-1
```

In a pipeline, start this command only for exit code 1. Exit code 75 means that the run waits for an approval.

## For real use

- In `workflow.py`, change the two `base_url` values, the paths, and the fields of `Health`.
- Set `DEPLOY_TOKEN` in the environment.
- If a service needs time to start, write `@wf.step("check_api", retries=5, backoff_s=2)`.
- Accept the new version with the first command.

## Operator policy

Without a policy, the release asks for an approval. This policy is for a pipeline without a person. It permits the release and its undo without a question.
Without `DELETE = "allow"`, the undo needs an approval, and fails in the pipeline.

```toml
# ~/.config/unop/policy.toml
[connections.releases]
base_url = "https://deploy.example.com"
methods = ["POST", "DELETE"]
paths = ["/v1/releases", "/v1/releases/*"]
secret_ref = "env://DEPLOY_TOKEN"
gates = { POST = "allow", DELETE = "allow" }

[connections.health]
base_url = "https://status.example.com"
methods = ["GET"]
paths = ["/health/api", "/health/web", "/health/worker"]
```

This file is for all workflows of your user. With a `[connections]` table, `unop` refuses each connection that is not in it. It also does not ask you to accept
a new version of a workflow if the file has a rule for each of its connections. Thus, with this policy, review each change of `workflow.py` before the pipeline
gets it.
