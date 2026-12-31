"""unop eject RUN_ID: write a copy of the workflow that answers from rules, and asks the model only for other inputs."""

import argparse
import ast
import hashlib
import json
import os
import pprint
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from unop import storage
from unop.journal import Journal

from .learn import Example, answer, held_out, learn

RUNTIME = Path(".runtime")
TAIL = '''

# unop eject: {count} runs of {name}. The rules replace the model. Read them, and change a limit if you know better.
# limits: the values that a slot can have. An input outside the limits {fallback}.
from unop_eject import Compiled  # noqa: E402

RULES = {rules}

{variable}.runner = Compiled(RULES{file})
'''


class EjectError(Exception):
    """The runs cannot give rules."""


def examples(journal: Journal, run_id: str) -> list[Example]:
    found = []
    for attempt in journal.attempts(run_id):
        if attempt["state"] != "SUCCEEDED" or attempt["step_id"].startswith(("undo:", "hook:")):
            continue
        rows = [(row, json.loads(row["request"])) for row in journal.calls(attempt["attempt_id"]) if row["state"] == "APPLIED"]
        for index, (row, request) in enumerate(rows):
            if request["connection"] != "agent":
                continue
            calls = []
            for later, made in rows[index + 1:]:
                if made["connection"] != "tool":
                    break
                calls.append((made["target"], made["args"], json.loads(later["response"])["body"]))
            args = request["args"]
            found.append(Example(run_id, attempt["step_id"], args["output"], tuple(args["tools"]), (args["prompt"], *args["context"]), tuple(calls),
                                 json.loads(row["response"])["body"]))
    return found


def _variable(tree: ast.Module) -> str:
    """The name of the Workflow object. The static parser of unop uses the same form."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and isinstance(node.targets[0], ast.Name):
            if getattr(node.value.func, "id", getattr(node.value.func, "attr", "")) == "Workflow":
                return node.targets[0].id
    raise EjectError("the file has no line such as wf = Workflow()")


def compose(source: str, name: str, rules: Sequence[Any], count: int, model: bool) -> str:
    tree = ast.parse(source)
    lines = source.splitlines()
    main = next((node.lineno - 1 for node in tree.body if isinstance(node, ast.If) and "__name__" in ast.unparse(node.test)), len(lines))
    head = re.sub(r'(?m)^(# name = )"([^"]*)"', r'\1"\2-compiled"', "\n".join(lines[:main]).rstrip(), count=1)
    tail = TAIL.format(count=count, name=name, rules=pprint.pformat(list(rules), width=140, sort_dicts=False), variable=_variable(tree),
                       file=", __file__" if model else "", fallback="goes to the model" if model else "stops the step")
    return head + tail + ("\n\n" + "\n".join(lines[main:]) if main < len(lines) else "") + ("\n" if main < len(lines) else "")


def eject(run_id: str, *, only: bool, free: Sequence[str], minimum: int, out: str | None, model: bool) -> int:
    if not storage.exists(RUNTIME):
        raise EjectError(f"no journal in {RUNTIME.resolve()}. Use the directory where you started the run")
    journal = storage.journal(RUNTIME)
    try:
        run = journal.run(run_id)
        path = Path(run["workflow_path"])
        source = path.read_text(encoding="utf-8")
        if hashlib.sha256(path.read_bytes()).hexdigest() != run["code_digest"]:
            raise EjectError(f"{path} changed after the run")
        same = [row for row in map(lambda item: journal.run(item["run_id"]), reversed(journal.recent(10_000)))
                if row["state"] == "SUCCEEDED" and (row["run_id"] == run_id or not only and row["workflow_path"] == run["workflow_path"] and all(
                    row[key] == run[key] for key in ("code_digest", "manifest_digest")))]
        if run_id not in [row["run_id"] for row in same]:
            raise EjectError(f"run {run_id} is {run['state']}, not SUCCEEDED")
        found = [example for row in same for example in examples(journal, row["run_id"])]
    finally:
        journal.close()
    if not found:
        raise EjectError("the run made no agent call. Its workflow uses no model already")
    rules = learn(found, free=free, minimum=minimum)
    target = Path(out) if out else path.with_name(f"{path.stem}_compiled.py")
    if target.exists():
        raise EjectError(f"{target} exists")
    text = compose(source, run["workflow_id"], rules, len(same), model)
    compile(text, str(target), "exec")
    with target.open("x", encoding="utf-8") as file:
        file.write(text)
    covered = sum(answer(rules, example) is not None for example in found)
    right, wrong, asks = held_out(found, free=free, minimum=minimum) if len(same) > 1 else (0, 0, len(found))
    print(f"created {target}: {len(rules)} rules from {len(found)} agent calls of {len(same)} runs")
    for rule in rules:
        limits = ", ".join(f"slot {key}: {json.dumps(value)[1:-1]}" for key, value in rule["limits"].items()) or "no slots: the same input each time"
        print(f"  {rule['step']:<20} {rule['examples']} examples  {limits[:200]}")
    print(f"known inputs: {covered} of {len(found)} get their answer from a rule")
    print(f"held-out test: {right} the same answer, {wrong} a different answer, {asks} ask the model")
    if wrong:
        print("warning: the rules gave a different answer for a run that they did not know. Read the rules, or collect more runs", file=sys.stderr)
    print(f"\nNext:\n  unop check {shlex.quote(os.path.relpath(target))}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-eject", description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--only", action="store_true", help="use this run only. Default: all SUCCEEDED runs of the same version")
    parser.add_argument("--free", action="append", default=[], metavar="FIELD", help="an output field whose words can be different, such as summary. "
                        "The rule uses the words of the last run. For a text output, the name is output")
    parser.add_argument("--min", type=int, default=3, metavar="N", dest="minimum", help="a name in the input can have any value after N different values. Default: 3")
    parser.add_argument("--out", metavar="FILE", help="default: WORKFLOW_compiled.py beside the workflow")
    parser.add_argument("--no-model", action="store_true", help="stop the step for an input that no rule covers")
    args = parser.parse_args(argv)
    try:
        return eject(args.run_id, only=args.only, free=args.free, minimum=max(args.minimum, 2), out=args.out, model=not args.no_model)
    except (EjectError, LookupError, OSError, SyntaxError) as error:
        print(f"unop-eject: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
