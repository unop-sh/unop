"""MIGRATION_REPORT.md: what became of each item of the source."""

from collections.abc import Mapping

from .ir import WorkflowIR, changes
from .scrub import Scrubber

WORDS = {"step": "converted", "part": "in a different step", "trigger": "trigger", "note": "comment", "manual": "**manual review**"}


def render(flow: WorkflowIR, scrub: Scrubber, undos: Mapping[str, str]) -> str:
    counts = count(flow)
    done = counts["nodes"] - counts["manual"]
    lines = [f"# Migration report: {cell(flow.name)}", "", f"Source: {flow.source_format}. {counts['nodes']} items: {done} converted, {counts['manual']} for a manual review.", "",
             "## What to do", ""]
    todo = ["Read `workflow.py` and `config.toml`."]
    if counts["manual"] or flow.manual_items:
        todo.append("Do each item below **Manual Review Required**. A real run stops at each part that is not converted.")
    if refs := sorted({row.secret_ref for row in flow.connections.values() if row.secret_ref}):
        todo.append(f"Give unop the secrets: {', '.join(f'`{ref}`' for ref in refs)}. Change each secret that the source had in plain text: other persons can have it.")
    if flow.runner:
        todo.append(f"Give the key of the model to the runner. See `unop docs {flow.runner[0]}`. Without it, `unop check` can show a problem.")
    if hosts := [row.base_url for row in flow.connections.values() if any(word in row.base_url for word in ("://your-", "smtp.example.com", "runner.example.com"))]:
        todo.append(f"Set your own address in `packs/`: {', '.join(f'`{host}`' for host in hosts)}.")
    if names := [name for name, value in flow.vars.items() if value == "example"]:
        todo.append(f"Set the real values in `[vars]` of `config.toml`, or give them with `--var`: {', '.join(f'`{name}`' for name in names)}.")
    if stubs := [name for step, name in undos.items() if not next(item for item in flow.steps if item.id == step).undo]:
        todo.append(f"Write the undo handlers: {', '.join(f'`{name}`' for name in stubs)}. Until then, `unop rollback` stops there.")
    todo += ["`unop check workflow.py`", "`unop run workflow.py --dry-run --fixtures fixtures.json`"]
    lines += [f"{number}. {item}" for number, item in enumerate(todo, 1)]
    lines += ["", "## Each item of the source", "", "| Item | Type | Result | Where |", "| --- | --- | --- | --- |", *(f"| {cell(node.label)} | {cell(node.type)} | {WORDS[node.result]} | {cell(node.detail)} |" for node in flow.nodes)]
    if flow.triggers:
        lines += ["", "## Triggers", "", "They are off. `config.toml` has the lines that turn them on.", "", *(f"- {cell(trigger.label)}: {cell(trigger.detail or trigger.kind)}" for trigger in flow.triggers)]
    if flow.connections:
        lines += ["", "## Connections", "", "| Connection | Address | Preset | Secret |", "| --- | --- | --- | --- |",
                  *(f"| {row.name} | `{row.base_url}` | {f'`pack:{row.preset}`' if row.preset else '-'} | {f'`{row.secret_ref}`' if row.secret_ref else '-'} |" for row in flow.connections.values())]
    lines += ["", "## Secrets", ""]
    lines += ["unop-import removed these values. None of them is in the new files.", "", "| Item | Field | Now |", "| --- | --- | --- |", *(f"| {cell(where)} | {cell(field)} | `{instead}` |" for (where, field), instead in scrub.fields.items())] \
        if scrub.fields else ["unop-import found no secret in the source. Look yourself too: a program cannot know each form of a secret."]
    if undos:
        lines += ["", "## Undo handlers", "", "| Step | Handler | State |", "| --- | --- | --- |",
                  *(f"| `{step}` | `{name}` | {'ready. Read it' if next(item for item in flow.steps if item.id == step).undo else 'a stub: write it'} |" for step, name in undos.items())]
    if final := [step.id for step in flow.steps if step.irreversible and changes(step)]:
        lines += ["", f"These steps cannot be undone, and unop asks before each one: {', '.join(f'`{name}`' for name in final)}."]
    lines += ["", "## Manual Review Required", ""]
    if not flow.manual_items:
        lines.append("Nothing.")
    for item in flow.manual_items:
        lines += [f"### {cell(item.label)}", "", f"{item.why}.", ""]
        if item.source.strip():
            fence = "~~~~"
            while fence in item.source:
                fence += "~"
            rows = item.source.splitlines()
            lines += [fence, *rows[:200], *([f"... and {len(rows) - 200} more lines in the source"] if len(rows) > 200 else []), fence, ""]
    if flow.source_format == "n8n":
        lines += ["", "## A difference to the source", "", "n8n starts a node one time for each item of its input. A step of unop runs one time. Write a `for` statement where the source has several items."]
    return "\n".join(lines).rstrip() + "\n"


def count(flow: WorkflowIR) -> dict[str, int]:
    found = {word: sum(node.result == word for node in flow.nodes) for word in WORDS}
    return {"nodes": len(flow.nodes), **found}


def cell(value: str) -> str:
    """One cell of a table: no line break, no new column, no HTML, and no link."""
    line = " ".join("".join(character if character.isprintable() else " " for character in value).split())
    for sign, instead in (("\\", "\\\\"), ("|", "\\|"), ("<", "&lt;"), ("[", "\\["), ("`", "'")):
        line = line.replace(sign, instead)
    return line[:200]
