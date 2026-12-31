# unop-site

Static documentation pages for a unop workspace: what each workflow does, what it can contact, and who must approve.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-site"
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
unop-site build . --out site
```

Open `site/index.html`.

## Reference

```bash
unop-site build ./my-workspace --out ./my-site
```

Open `my-site/index.html`, or read `my-site/index.md` on a Git server. The pages load nothing from a network.

`--theme DIR` adds your `theme.css` or replaces a file: see `docs/ui-customization.md` in the source repository.

| Page | Contents |
| --- | --- |
| Index | All workflows with a search field, and the workflows that cannot be read |
| One for each workflow | A flow diagram (as a picture and as Mermaid text), connections, requests, approvals, undo, tools, hooks, routes, plugins, agent folder, subflows, commands, digests |

## Limits

- It does not execute workflow code. It uses the same plan as `unop check`, and the syntax tree.
- With `@wf.main`, Python code decides the order. The diagram then shows the calls in the order of the source, and says so.
- The approval column uses the operator policy of the computer that runs `unop-site`.
- Secrets: only the reference is shown, such as `vault://secret/data/itsm#token`. The names of the variables are shown, but not
  their values. If an `env://` variable of a manifest is set, its value is redacted. A secret that is written in a description
  is not known to `unop-site`, thus it stays.
- A build writes only to a new directory, or to a directory of an earlier build. It deletes pages of workflows that do not exist.
- Exit code 1: at least one workflow cannot be read. The other pages are complete.
