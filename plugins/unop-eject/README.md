# unop-eject

Make a copy of a workflow that answers from rules, not from a model. The rules come from the journal of runs that succeeded.

## Quick start

Paste this into an empty directory. It sends nothing. The last command shows the plan again: answer `y` to accept this version.

```bash
cat > config.toml <<'EOF'
[workflow]
name = "try-eject"
EOF
cat > workflow.py <<'EOF'
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import StepContext, Workflow
from unop.defaults.mock_runner import MockAgentRunner

wf = Workflow(runner=MockAgentRunner(output="hello"))


@wf.step("answer")
async def answer(ctx: StepContext) -> str:
    return str(await ctx.agent.run("Say hello.", output_type=str))
EOF
unop check workflow.py
unop run workflow.py --dry-run
```

Then make a real run with the mock model, which needs no key, and use its run ID:

```bash
unop run workflow.py
```

```bash
unop eject RUN_ID
```

## Reference

```bash
unop eject RUN_ID
```

The command reads all `SUCCEEDED` runs of the same workflow version. It writes `WORKFLOW_compiled.py` beside the workflow. It calls no model.

## What the copy does

- Your steps, requests, tools, and undo handlers stay the same.
- For a known input, a rule gives the tool calls and the output. No token is used.
- For each other input, the model of the manifest answers. With `--no-model`, the step fails.
- Policy, approvals, journal, replay, and rollback work as before. A rule cannot permit a call.

## What a rule covers

The command compares the inputs of the runs. A part that is different between runs is a slot.

| Slot | Limit |
| --- | --- |
| A number | The range from the smallest to the largest seen value |
| A name that had 3 or more values for each behavior | Any value. `--min N` changes the 3 |
| Each other name | The seen values |

An output or a tool argument can contain a slot, for example the host name. If the slots do not explain a difference, the runs give two rules. If two
rules give different answers for one input, the model answers. If a read tool gives a result with a new form or value, the model answers. After a
change, such a result stops the step, and unop undoes the change.

## Read the report

```text
created disk_compiled.py: 2 rules from 10 agent calls of 10 runs
known inputs: 10 of 10 get their answer from a rule
held-out test: 6 the same answer, 0 a different answer, 4 ask the model
```

For the held-out test, the command makes rules without one run and then asks for that run. It does this for each run. A different answer is a
warning: read the rules, or collect more runs.

## Options

- `--free summary`: the words of this output field do not matter. The rule uses the words of the last run. Use it for free text of a model. For a
  text output, the name is `output`.
- `--only`: use this one run. `--min N`, `--out FILE`, `--no-model`: see `unop eject --help`.

## Limits

- The rules show what happened, not why. A person must read them before `unop check --accept`. They are a Python list at the end of the file, and
  you can change each limit.
- A time stamp or a counter in a prompt is a number that always grows. Remove it from the prompt, or set its limit to `{"any": True}`.
- Secrets are not in the journal, thus not in the rules. Other content of prompts and outputs is in the file.
- `unop run --isolate` refuses the file, because it contains a runner.
