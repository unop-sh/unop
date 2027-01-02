# unop-agentdir

Reads agent folders, such as `.agents`, `.claude`, `.codex`, and `.opencode`, for `ctx.agent.run`.

## Quick start

Paste this into an empty directory. It sends nothing: the answers come from `fixtures.json`. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
runner = "openai-compat"

[workflow]
name = "try-agentdir"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-openai-compat", "unop-agentdir"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.step("answer")
async def answer(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Say hello.", output_type=str))
EOF
mkdir -p .agents/rules
cat > .agents/rules/short.md <<'EOF'
Answer in one word.
EOF
echo '{"agent answer": {"output": "hello"}}' > fixtures.json
unop check workflow.py
unop run workflow.py --dry-run --fixtures fixtures.json
```

The plan lists the rule `short` of the folder. Select your own `runner` for a real run.

## Reference

```bash
uv add "unop-plugins[agentdir]"
```

Select the folder in the manifest. The path is relative to the workflow. The default is `.agents`, if it exists.

```toml
agent_dirs = [".claude"]
```

| Files | Effect |
| --- | --- |
| `AGENTS.md`, or `CLAUDE.md` if there is no `AGENTS.md` | Always in the context: from the folder, and from beside the folder |
| `rules/**/*.md` | In the context. With `paths`, only if the step read a file that matches |
| `skills/<name>/SKILL.md` | `ctx.agent.run(..., skills=["name"])`. With `tools=["skill"]`, the agent selects |
| `agents/<name>.md`, `agents/<name>.toml` | `ctx.agent.run(..., agent="name")`. Its `tools` can only remove tools |
| `commands/**/*.md`, `prompts/*.md` | `ctx.agent.run(command="name", arguments="...")`. `$1` is the first argument |
| `hooks` in `settings.json`, `hooks.json`, `hooks/hooks.json` | Hooks of the type `command` |
| `.mcp.json` | Servers for the plugin `unop-mcp`. Tool names are `mcp__<server>__<tool>` |

| Event in the folder | Event of `unop` |
| --- | --- |
| `SessionStart`, `SessionEnd` | `run.start`, `run.end` |
| `UserPromptSubmit`, `Stop` | `agent.before`, `agent.after` |
| `PreToolUse`, `PostToolUse` | `call.before`, `call.after` |

- A folder is code. The digest of each file is a part of the accepted version. A change needs a new acceptance, if no operator rule covers the workflow.
- A folder never adds authority. `tools`, `allowed-tools`, and `permissions` can only restrict.
- The plugin only reads. It never executes a file. A restriction that it cannot read is an error.
- `unop check` lists each item that has no effect.
- A symbolic link to a directory, or out of the folder, is refused.
