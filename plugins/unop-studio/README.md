# unop-studio

Optional. A graph of a workflow in the browser. The files on disk are the only state: the page shows them, and each change goes back to one file as a small
difference. There is no build step and no second format.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-studio"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("greet")
async def greet(ctx: StepContext) -> str:
    return "hello"
EOF
unop check workflow.py
unop run workflow.py --dry-run
```

Then, in the same directory:

```bash
unop-studio --root .
```

## Reference

```bash
uv pip install "unop-plugins[studio]"
```

```bash
unop-studio --root ./my-workspace
```

It prints an address and the place of the token. The program is `unop-daemon` with the studio as its first tab, on port 7071, and without webhooks. To add the
studio to a daemon that you have, name it in `~/.config/unop/daemon.toml`:

```toml
[ui.panels.studio]
title = "Studio"
actions = ["dry-run", "edit", "create", "approve"]     # an action that is not in the list has no button
```

## What it shows

| Card | Source |
| --- | --- |
| Step, with each request | `@wf.step` in `workflow.py`. A badge shows what the policy says now: ALLOW, ASK, or DENY |
| Route | `[[routes]]` in `routes.toml`, `config.toml`, or `workflow.py` |
| Agent call, subflow, hook | `ctx.agent.run`, `[subflows]`, `[[hooks]]` |

A link shows the undo handler. A label such as `env://API_TOKEN` is the name of a secret, never its value. The studio reads the files and the output of
`unop check`. It does not execute the workflow to draw the graph.

**Graph**, **Split**, and **Code** change the view. Code shows the files of the workflow. After a change, it marks each line that is different from the start.

The list of runs shows a run in the graph: the path, the step that works or waits now, a failure, and a rollback. *Show in Studio* at a run does the same.

**Settings** starts with the same plan in plain words. If an approval of this workflow is open, the button **1 approval waiting** shows its card: the exact action,
its undo, the rule, and who answered.

**New workflow** (`create`) makes a folder from a template of `unop init --list-templates`. Nothing runs.

## What it changes

| Part | File |
| --- | --- |
| `retries`, `backoff_s`, `scope`, `key` of a step | `workflow.py`: only this argument |
| Variables, connections, routes, hooks | The file that has the setting now. A new route or hook goes to `routes.toml` or `hooks.toml` |

1. The studio makes the new text. Comments and the other lines stay.
2. `unop check` runs on a copy. If it finds a problem, no file changes, and the page shows the reason.
3. If the file changed on disk after you loaded the graph, the studio does not write.

The view *Plugins & Guardrails* of the same page switches plugins of a workflow off and on, and attaches local packs, in `config.toml` or `[tool.unop]`. Only an admin can
do that. See the README of `unop-daemon`.

**A changed version needs a new acceptance in a terminal**, unless the operator rules cover the workflow. The page cannot accept. If the operator rules cover the
workflow, the studio also refuses a new or changed `command` of a hook: a page must not start a program that no person accepted.

## Dry run

**Dry run** does `unop run --dry-run` with the `fixtures.json` beside the workflow. Nothing is sent. The graph shows the path, the branch, the gates, and the output of
each step. The workflow code runs on the server, thus the version must be accepted.

## Keys

| Key | Use |
| --- | --- |
| Cmd+K or Ctrl+K | Search for a part or an action |
| Arrows | Go to the next card |
| `+`, `-`, `0` | Zoom in, zoom out, show all |
| Enter, Escape | Open and close the settings of a card |

Drag or scroll to move. Hold Ctrl or Cmd and scroll to zoom.

## Style

The studio uses the names in `theme.css`. To replace one of its files, put your copy in `ui_dir`, for example `ui/plugins/studio/studio.css`.
See `docs/ui-customization.md` in the source repository.

## Limits

- It does not create steps, and it does not change Python code other than the four arguments.
- With `@wf.main`, it finds the order from `if`, loops, `try`, and `gather`. It does not follow a helper function that calls steps.
- A text such as `...` in an address is a value that only the run knows.
- In `unop-hub`, the studio is read-only, and the server needs the studio too.
- With `unop-access`, only the role `admin` can change a file. Each role can see the graph and the files of the workflow.
- One change is one file. There is no undo button: use Git.

## Tests

`uv run pytest plugins/unop-studio/tests`. The browser test needs Node 22 and Chrome. Without them, it skips.
