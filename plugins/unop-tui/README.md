# unop-tui

Optional. See the runs of a workspace live in the terminal, and approve or deny the actions that wait. It uses only the standard library.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-tui"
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
unop-tui
```

## Reference

```bash
uv pip install "unop-plugins[tui]"
unop-tui --workspace /srv/workflows      # default: this directory
unop-tui graph workflow.py               # the steps, approvals, and branches as a graph
```

| Key | Action |
| --- | --- |
| `↑` `↓`, or `k` `j` | Select a run |
| `n` | Select the next run with an open approval |
| `a`, `d` | Approve or deny the action on the screen, then continue the run. It asks first |
| `s` | Send a directive to the next agent call |
| `p`, `r` | Pause, resume |
| `b` | Roll back the run. It asks first |
| `g` | Show the graph of the workflow of this run, with the state of each step. `g` closes it |
| `c` | Copy the run ID. A second `c` copies the command that rolls back the run. This also works through SSH |
| `/fx off`, `snow`, `stars`, `rain` | Particles in the background. Also `--fx snow`. Default: off |
| `q` | Stop. The runs continue |

| Option | Effect |
| --- | --- |
| `--url URL` | The address of `unop-daemon` or `unop-studio`. The screen shows it, and each run ID is a link to it |
| `--kitty-split` | The key `k` opens `unop logs RUN -f` in a second pane of Kitty. Without this option, `k` selects the run above. Kitty needs `allow_remote_control` and `listen_on` |

- Each action starts the program `unop`, so the policy, the acceptance, and the approval drivers apply as always. The journal has your system user as the actor.
- If an action is too long for the window, the screen says so, and names the command that shows all of it.
- Pasted text never answers a question and never presses a key.
- `NO_COLOR` removes the colors. A pipe and `TERM=dumb` get plain text one time.
- While the graph is open, `a` and `d` first show the action again. You always see the action before the question.
- The screen has the newest 100 runs of one workspace. For several workspaces or computers, see `unop-daemon` and `unop-hub`.
- It needs a Unix terminal. It does not work on Windows without WSL.

## The graph

`unop-tui graph workflow.py` uses `unop check` and the syntax tree. It never executes the workflow. Each box has the requests of one step, with the decision of the policy (`ALLOW`, `ASK`, `DENY`), and the undo handler. A step that asks has a yellow border.

- `--format auto` is the default: an image in Ghostty, Kitty, and WezTerm, and text in all other terminals.
- `--format unicode` is always text. `--format kitty` is an image also with `NO_COLOR`. A pipe always gets text.
- If the workflow has `@wf.main`, the graph follows its `if`, loops, `try`, and `gather`. It does not follow a call to a helper function.
- The exit code is 1 if `unop check` finds a problem.

## Terminals

The program finds the terminal from its environment variables. It sends each terminal only these codes:

| Terminal | Image | Tab progress | Alert | Links, clipboard, no flicker | Kitty keyboard |
| --- | --- | --- | --- | --- | --- |
| Ghostty | yes | yes | OSC 777 | yes | yes |
| Kitty | yes | yes | OSC 99 | yes | yes |
| WezTerm | yes | yes | OSC 777 | yes | yes |
| iTerm2 | text | yes | OSC 9 | yes | yes |
| Windows Terminal, with WSL | text | yes | no | yes | no |
| VS Code | text | yes | no | yes | no |
| Tabby, xterm.js, `xterm-256color` | text | no | no | yes | no |
| tmux, screen, Zellij | text | no | no | yes | no |
| A pipe, `TERM=dumb`, a terminal that is not known | text | no | no | no | no |

- Most old versions of these terminals ignore a code that they do not know. Some terminals ask you before a program can use the clipboard, or have a setting for it.
- The tests check the codes in a pseudo-terminal. They do not start each of these terminals.
- The progress in the tab is yellow while an approval waits, and red if the newest run failed.
- You get one alert for each new approval, and for a run that needs its operator. An approval that was open before the start gives no alert.
- `UNOP_TERM=plain` stops all these codes. `UNOP_TERM=full` sends all of them, also to a terminal that is not known. `auto` is the default.
- Each code goes through a filter: a name, an error, or an address from a workflow cannot send a code of its own. A link is only `http`, `https`, or `file`.
- Each way out resets the terminal: `q`, Ctrl+C, an error, and the signals TERM, HUP, and INT. After `kill -9`, use the command `reset`.
