# unop-ui

The shared look and scripts of `unop-daemon`, `unop-hub`, and `unop-site`. It is a library. It has no program and no dependency other than
`unop`. There is no build step, no font, and no file from a network.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-ui"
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

`unop-site`, `unop-daemon`, and `unop-hub` show their pages with this library. Change the look with `--theme DIR`.

## Reference

| File | Use |
| --- | --- |
| `tokens.css` | The names that all pages use: colors, fonts, distances, motion |
| `theme.css` | Empty. Your own file replaces it |
| `style.css` | The style of all parts. It uses the names of `tokens.css` only |
| `theme.js` | Sets the saved dark or light theme before the page shows |
| `kit.js` | Page parts: command palette, drawer, toasts, dialogs, sidebar, icons, event list, panels |
| `run.js` | Runs, approvals, and their actions |
| `insight.js` | Connections, audit, and numbers |
| `guard.js` | Plugins & Guardrails: the state of each plugin, and the switches of an admin |
| `starter.js` | The list of templates, and a plan in plain words |
| `login.js` | Sign-in |

`assets.py` finds a file in this order: `ui_dir` of the operator, the package of the program, this library.
`docs/ui-customization.md` in the source repository shows how to change the look and how to add a tab.
