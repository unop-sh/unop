"""Write a workflow as files: workflow.py, config.toml, packs/imported.toml, fixtures.json, the scripts, and the report. The same source gives the same files."""

import ast
import json
import math
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import PurePosixPath
from typing import Any

from .ir import EVENT, NOW, VARS, Condition, Either, Logic, Ref, Step, Test, Text, Unknown, Value, WorkflowIR, changes, parts, unique, values, walk
from .report import render as report
from .scrub import Scrubber

WIDTH = 150
NOWHERE = "https://not-converted.invalid"  # RFC 2606: this name never has an address, thus a real run stops there
NUMBERS = (">", "<", ">=", "<=")

VALUE = '''def value(ctx: StepContext, steps: str | tuple[str, ...], *path: str | int) -> Any:
    """One value of the output of a step. Of several steps, the last one that ran. "event" is the event of the trigger."""
    found: Any = None
    for name in [steps] if isinstance(steps, str) else reversed(steps):
        with contextlib.suppress(LookupError):
            found = ctx.vars["event"] if name == "event" else ctx.output(name)%s
            break
    else:
        raise LookupError(f"no output of {steps}")
    for key in path:
        try:
            found = found[key]
        except (LookupError, TypeError):
            raise LookupError(f"{name} has no {'.'.join(map(str, path))}") from None
    return found
'''
EITHER = '''def either(*options: Callable[[], Any]) -> Any:
    """The first value that is there and is not empty. If there is none, the last one."""
    for option in options[:-1]:
        with contextlib.suppress(LookupError):
            if found := option():
                return found
    return options[-1]()
'''
HAS = '''def has(ctx: StepContext, steps: str | tuple[str, ...], *path: str | int) -> bool:
    """True if the value is there and is not null."""
    try:
        return value(ctx, steps, *path) is not None
    except LookupError:
        return False
'''
REACHED = '''def reached(ctx: StepContext, *before: tuple[str, str | None]) -> bool:
    """True if one of the steps before this one ran, and selected this one. The branches of this workflow mix, thus [[routes]] cannot show them."""
    found: list[tuple[Any, str | None]] = [(ctx.output(name), case) for name, case in before]
    return any(output != SKIPPED and (case is None or output["case"] == case) for output, case in found)
'''


def files(flow: WorkflowIR, scrub: Scrubber, pack: str = "packs/imported.toml") -> dict[str, str]:
    """The path of each file, and its text. No secret of the source is in a text."""
    flow = _clean(flow, scrub)
    writer = _Writer(flow)
    found = {"workflow.py": writer.python(), "config.toml": writer.config(pack), "fixtures.json": json.dumps(writer.fixtures(), indent=2, ensure_ascii=False) + "\n"}
    if flow.connections:
        found[pack] = writer.pack()
    for step in flow.steps:
        if step.kind == "command" and isinstance(step.fields, str):
            found[f"unop-scripts/{step.id}.sh"] = step.fields
    found["MIGRATION_REPORT.md"] = scrub.seal(report(flow, scrub, writer.undos))
    found = {name: content.encode("utf-8", "replace").decode() for name, content in found.items()}
    ast.parse(found["workflow.py"])  # a mistake of unop-import must not leave a file that Python cannot read
    return found


def _clean(flow: WorkflowIR, scrub: Scrubber) -> WorkflowIR:
    """The data without each secret, also one that a later item of the source showed. The secrets go before there is code: after that, a change of the text can change the code."""
    steps = [replace(scrub.data(step), cases=[(name, scrub.data(condition)) for name, condition in step.cases], undo=step.undo if scrub.seal(step.undo or "") == (step.undo or "") else None)
             for step in flow.steps]
    return replace(flow, name=scrub.seal(flow.name), steps=steps, layout=replace(flow.layout, steps=steps), connections={name: replace(scrub.data(row), name=name) for name, row in flow.connections.items()},
                   **{key: scrub.data(getattr(flow, key)) for key in ("triggers", "nodes", "manual_items", "vars", "notes")})


class _Writer:
    def __init__(self, flow: WorkflowIR) -> None:
        self.flow, self.layout = flow, flow.layout
        self.steps: list[Step] = self.layout.steps
        self.table = {step.id: step for step in self.steps}
        self.samples: dict[str, Any] = {}  # the step, or EVENT -> an example of its output, with all values that later steps use
        self.gaps: dict[str, list[tuple[str, str, Any]]] = {}  # the step -> (variable, expression, example)
        used = set(self.table)
        self.undos: dict[str, str] = {}  # the step -> the name of its undo handler
        for step in self.steps:
            if step.kind == "request" and changes(step) and not step.irreversible:
                self.undos[step.id] = unique(f"undo_{step.id}", used)
        self._demand()

    # Examples

    def _demand(self) -> None:
        """Each value that a step uses must be in the example of the step that gives it. The numbers come first, because a text cannot replace them."""
        tests = [(step, item) for step in self.steps for _, condition in step.cases for item in walk(condition) if isinstance(item, Test)]
        for step, item in sorted(tests, key=lambda row: row[1].op not in NUMBERS):
            right: Any = item.right
            numeric = item.op in NUMBERS and not isinstance(right, str)
            sample: Any = right if isinstance(right, (str, int, float, bool)) and right is not None else 2 if numeric else "example"
            if item.op in (">", "<") and numeric:
                sample = math.floor(sample) + 1 if item.op == ">" else math.ceil(sample) - 1
            elif item.op in (">", "<") and isinstance(sample, str):
                sample = sample + "1" if item.op == ">" else ""
            elif item.op == "true":
                sample = True
            elif item.op == "matches":  # a simple pattern without its signs is often a text that matches
                plain = re.sub(r"\\(.)", r"\1", re.sub(r"(?<!\\)(?:\.\*|\.\+|[\^$()])", "", str(right)))
                sample = next((text for text in ("example", plain) if re.search(str(right), text)), "example")
            self._want(step, item.left, sample)
            self._want(step, item.right, 1 if numeric else "example")
        for step in self.steps:
            if step.method == "SEND":
                self._want(step, step.path.parts[0], "ops@example.com")
        for step in self.steps:
            for part in values(step):
                for item in walk(part):
                    if isinstance(item, (Ref, Unknown)):
                        self._want(step, item, True if any(item is condition for _, case in step.cases for condition in _conditions(case)) else "example")

    def _want(self, step: Step, item: Any, sample: Any) -> None:
        if isinstance(item, (Text, Either)):
            for part in item.parts:
                self._want(step, part, "example")
        if isinstance(item, Unknown):
            rows = self.gaps.setdefault(step.id, [])
            if all(expression != item.text for _, expression, _ in rows):
                rows.append((f"gap_{len(rows) + 1}", item.text, sample))
        if not isinstance(item, Ref) or item.sources[0] in (VARS, NOW):
            return
        for source in item.sources:
            made = self.table.get(source)
            if made and made.kind == "set":  # the value comes from a step before
                inner: Any = made.fields
                path = list(item.path)
                while path and isinstance(inner, (dict, list)):
                    inner = inner[path.pop(0)]  # type: ignore[index]
                if isinstance(inner, Ref):
                    self._want(made, Ref(inner.sources, (*inner.path, *path)), sample)
                elif isinstance(inner, Unknown) and path:
                    self._want(made, inner, _nested(None, tuple(path), sample))
                elif isinstance(inner, Unknown):
                    self._want(made, inner, sample)
            else:
                self.samples[source] = _nested(self.samples.get(source), item.path, sample)

    def fixtures(self) -> dict[str, Any]:
        rows: dict[str, Any] = {}
        for step in self.steps:
            sample = self.samples.get(step.id, {})
            if step.kind == "request":
                base = self.flow.connections[step.connection]
                target = "".join(re.sub(r"[\[\]?*]", "?", part) if isinstance(part, str) else "*" for part in step.path.parts)
                key = f"{step.method} {base.base_url}{'' if base.type == 'http' else '/'}{target}"
                rows[key] = {"body": _merged(rows[key]["body"], sample) if key in rows else sample}
            elif step.kind == "command":
                key = f"EXEC {self.flow.connections[step.connection].base_url}/{step.path.parts[0]}"
                rows[key] = {"body": {"exit_code": 0, "stdout": "", "stderr": ""} | (sample if isinstance(sample, dict) else {}) | (rows[key]["body"] if key in rows else {})}
            elif step.kind == "agent":
                output = sample.get("output") if isinstance(sample, dict) else None
                rows[f"agent {step.id}"] = {"output": {name: _typed(kind, (output or {}).get(name) if isinstance(output, dict) else None) for name, kind in self._answer(step).items()} if self._answer(step) else
                                            output if isinstance(output, str) else "example"}
            elif step.kind == "manual":
                rows[f"GET {NOWHERE}/{step.id}"] = {"body": sample}
            for name, _, example in self.gaps.get(step.id, []):
                rows[f"GET {NOWHERE}/{step.id}/{name}"] = {"body": example}
        return dict(sorted(rows.items(), key=lambda row: (row[0].count("*") + row[0].count("?"), -len(row[0]))))  # the first match wins, thus the exact ones come first

    def _answer(self, step: Step) -> dict[str, str]:
        """The fields of the answer of a model: from the source, or the ones that later steps use."""
        sample = self.samples.get(step.id)
        used = sample.get("output") if isinstance(sample, dict) else None
        names = {key: "Any" for key in used if isinstance(key, str) and key.isidentifier()} if isinstance(used, dict) else {}
        return names | step.answer

    # Python

    def python(self) -> str:
        body = "\n\n".join(self._step(step) for step in self.steps)
        source = "\n\n".join(block for block in (self._undo(step) for step in self.steps) if block)
        classes = "\n\n".join(f"class {_class(step)}(BaseModel):\n" + "\n".join(f"    {name}: {kind}" for name, kind in self._answer(step).items()) + "\n" for step in self.steps if step.kind == "agent" and self._answer(step))
        code = "\n\n".join(block for block in (classes, source.strip("\n") + "\n" if source else "", body) if block)
        helpers = []
        if re.search(r"\b(?:value|has)\(ctx", code):
            helpers.append(VALUE % ('\n            if found == SKIPPED:\n                continue' if self.layout.before is not None else ""))
        if "has(ctx" in code:
            helpers.append(HAS)
        if "either(lambda" in code:
            helpers.append(EITHER)
        if self.layout.before is not None and "reached(ctx" in code:
            helpers.append(REACHED)
        code = "\n\n".join([*helpers, code])
        imports = [f"import {name}" for name in ("contextlib", "json", "re") if re.search(rf"(?m)^(?!\s*#).*\b{name}\.", code)]
        third = ["from pydantic import BaseModel"] if classes else []
        head = ["# /// script", '# requires-python = ">=3.12"', f"# dependencies = {json.dumps(self._packages())}", "# [tool.unop]", f'# name = {json.dumps(_slug(self.flow.name))}', "# ///",
                f'"""{_plain(self.flow.name)}. From {self.flow.source_format}, by unop-import. Read MIGRATION_REPORT.md before a real run."""', "", *imports, *(["from collections.abc import Callable"] if EITHER in code else []), *(["from datetime import UTC, datetime"] if "datetime.fromtimestamp(" in code else []), *(["from typing import Any"] if "Any" in code else []),
                *(["from urllib.parse import quote"] if "quote(" in code else []), "", *third, "from unop import StepContext, Workflow", "", "wf = Workflow()"]
        if self.layout.before is not None and "SKIPPED" in code:
            head.append('SKIPPED = {"skipped": True}')
        notes = ["", *[line for note in self.flow.notes for line in ("# " + _plain(row, 400) for row in note.splitlines()[:40] if row.strip())]] if self.flow.notes else []
        return re.sub(r"\n{4,}", "\n\n\n", "\n".join([*head, *notes, "", "", code.strip()])) + "\n"

    def _packages(self) -> list[str]:
        found = ["unop"]
        if any(row.preset for row in self.flow.connections.values()):
            found.append("unop-connectors")
        found += sorted({{"ssh": "unop-ssh", "smtp": "unop-mail"}[row.type] for row in self.flow.connections.values() if row.type != "http"})
        found += [f"unop-{self.flow.runner[0]}"] if self.flow.runner else []
        schemes = {str(row.secret_ref).partition("://")[0] for row in self.flow.connections.values()}
        return [*found, *(["unop-vault"] if "vault" in schemes else [])]

    def _undo(self, step: Step) -> str:
        if step.id not in self.undos:
            return ""
        name = self.undos[step.id]
        head = f'@wf.undo("{name}")\nasync def {name}(ctx: StepContext, data: Any) -> None:\n'
        if step.undo:
            return f"{head}    {step.undo}\n"
        what = _plain(step.label)
        return f'{head}    """TODO: write how to take back {what!r}. data is the answer of its request."""\n    raise NotImplementedError({json.dumps(f"write how to take back {what}", ensure_ascii=False)})\n'

    def _step(self, step: Step) -> str:
        before = self.layout.before[step.id] if self.layout.before is not None else []
        lines = [f'@wf.step("{step.id}")', f"async def {step.id}(ctx: StepContext) -> Any:"]
        lines.append(f'    """{_plain(step.label)} ({_plain(step.type)}){". " + _plain(step.note, 300) if step.note else ""}"""')
        if before:
            lines += [f"    if not reached(ctx, {', '.join(repr(row).replace(chr(39), chr(34)) for row in before)}):", "        return SKIPPED"]
        names: dict[str, str] = {}
        for name, expression, _ in self.gaps.get(step.id, []):
            names[expression] = name
            lines += [f"    # TODO: write this expression in Python: {_plain(expression, 300)}", f'    {name} = (await ctx.request("not_converted", "GET", "/{step.id}/{name}")).body']
        return "\n".join([*lines, *("    " + line if line else "" for row in self._body(step, _Code(names)) for line in row.split("\n")), ""])

    def _body(self, step: Step, code: "_Code") -> list[str]:
        match step.kind:
            case "request" | "command":
                http = self.flow.connections[step.connection].type == "http"
                undo = {"undo": self.undos[step.id]} if step.id in self.undos else {"irreversible": True} if changes(step) else {}
                rows = [json.dumps(step.connection), json.dumps(step.method), code.path(step.path, http), *(f"{key}={code.value(value)}" for key, value in step.args.items()),
                        *(f"{key}={json.dumps(value) if isinstance(value, str) else value}" for key, value in undo.items())]
                call = f"reply = await ctx.request({', '.join(rows)})"
                if len(call) > WIDTH or "\n" in call:
                    call = "reply = await ctx.request(\n" + "".join("    " + row.replace("\n", "\n    ") + ",\n" for row in [", ".join(rows[:3]), *rows[3:]]) + ")"
                if step.kind == "command":
                    return [call, "result: Any = reply.body", 'if result["exit_code"]:', f'    raise RuntimeError({json.dumps(_plain(step.label) + " failed", ensure_ascii=False)})', "return result"]
                return [call, "return reply.body"]
            case "set":
                return [f"return {code.value(step.fields)}"]
            case "choose":
                lines: list[str] = []
                for name, condition in step.cases:
                    if condition is True:
                        return [*lines, f'return {{"case": {json.dumps(name)}}}']
                    lines += [f"if {code.condition(condition)}:", f'    return {{"case": {json.dumps(name)}}}']
                return [*lines, 'return {"case": "none"}']
            case "agent":
                kind = _class(step) if self._answer(step) else "str"
                return [f"answer = await ctx.agent.run({code.value(step.prompt)}, output_type={kind})", 'return {"output": answer.model_dump()}' if kind != "str" else 'return {"output": answer}']
            case "approve":
                yes, no = (name for name, _ in step.cases[:2])
                asked = code.value(step.prompt)
                return [f"granted = await ctx.approve({asked if isinstance(step.prompt, str) and len(step.prompt) <= 1000 else f'str({asked})[:1000]'})", f'return {{"case": {json.dumps(yes)} if granted else {json.dumps(no)}}}']
            case "manual":
                return [f"# TODO: {_plain(step.note, 300)}. The original is in MIGRATION_REPORT.md", f'reply = await ctx.request("not_converted", "GET", "/{step.id}")', "return reply.body"]
        return ["return None"]

    # TOML

    def config(self, pack: str) -> str:
        flow = self.flow
        lines = [f"# From {flow.source_format}, by unop-import. Read MIGRATION_REPORT.md first."]
        if flow.connections:
            lines.append(f"packs = [{_toml(pack)}]")
        if flow.runner:
            lines.append(f"runner = {_toml(flow.runner[0])}")
            lines.append(f"model = {_toml(flow.runner[1])}" if flow.runner[1] else '# model = "NAME OF THE MODEL"')
        lines += ["", "[workflow]", f"name = {_toml(_slug(flow.name))}"]
        for trigger in flow.triggers:
            if trigger.plugin:
                lines += ["", f"# {_plain(trigger.label)}: {_plain(trigger.detail)}. Remove the # to turn it on.", trigger.plugin]
        if flow.runner and flow.runner[2]:
            lines += ["", f"[plugins.{flow.runner[0]}]", *(f"{key} = {_toml(value)}" for key, value in flow.runner[2].items())]
        rows = dict(flow.vars)
        if rows or EVENT in self.samples:
            lines += ["", "[vars]", *(f"{_key(name)} = {_toml(value)}" for name, value in rows.items())]
        if EVENT in self.samples:
            lines += ["# An example of the event, for --dry-run. The trigger replaces it. Never start a real run with it.", f"event = {_toml(self.samples[EVENT])}"]
        if self._open():
            lines += ["", "# The parts that unop-import did not convert ask this address. It does not exist, thus a real run stops there. Delete it when no step uses it.",
                      "[connections.not_converted]", f"base_url = {_toml(NOWHERE)}", 'methods = ["GET"]', 'paths = ["/*"]']
        for route in self.layout.routes:
            lines += ["", "[[routes]]", *(f"{key} = {_toml(value)}" for key, value in route.items())]
        return "\n".join(lines) + "\n"

    def _open(self) -> bool:
        return bool(self.gaps) or any(step.kind == "manual" for step in self.steps)

    def pack(self) -> str:
        presets = self.flow.pack_refs
        lines = [f'description = "The connections of {_slug(self.flow.name)}"', *([f"packs = {_toml(presets)}"] if presets else [])]
        for row in self.flow.connections.values():
            methods = row.methods
            lines += ["", f"[connections.{_key(row.name)}]", *([f"use = {_toml(row.preset)}"] if row.preset else [f"type = {_toml(row.type)}"] if row.type != "http" else []), f"base_url = {_toml(row.base_url)}",
                      f"methods = {_toml(methods)}", f"paths = {_toml(row.paths)}"]
            lines += [f"secret_ref = {_toml(row.secret_ref)}"] if row.secret_ref else []
            lines += [f"secret_header = {_toml(row.secret_header)}"] if row.secret_header else []
            lines += [f"headers = {_toml(row.headers)}"] if row.headers else []
        return "\n".join(lines) + "\n"


class _Code:
    """Python for values and conditions. gaps: the variable of each expression that nobody converted."""

    def __init__(self, gaps: Mapping[str, str]) -> None:
        self.gaps = gaps

    def value(self, item: Value) -> str:
        if isinstance(item, Ref):
            return f"json.dumps({self.ref(item)}, ensure_ascii=False)" if item.as_json else self.ref(item)
        if isinstance(item, Unknown):
            return self.gaps[item.text]
        if isinstance(item, Either):
            return f"either({', '.join(f'lambda: {self.value(part)}' for part in item.parts)})"
        if isinstance(item, str):
            return _long(item)
        if isinstance(item, Text):
            return self.text(item)
        if isinstance(item, dict):
            rows = [f"{json.dumps(key, ensure_ascii=False)}: {self.value(value)}" for key, value in item.items()]
            return _block("{", rows, "}")
        if isinstance(item, list):
            return _block("[", [self.value(value) for value in item], "]")
        return "None" if isinstance(item, float) and not math.isfinite(item) else repr(item)

    def ref(self, item: Ref, name: str = "value") -> str:
        if item.sources == (NOW,):
            return "datetime.fromtimestamp(ctx.now(), UTC).isoformat()"
        if item.sources == (VARS,):
            return "ctx.vars" + "".join(f"[{json.dumps(key, ensure_ascii=False)}]" for key in item.path)
        steps = [json.dumps(source.lstrip("@")) for source in item.sources]
        return f"{name}(ctx, {', '.join([steps[0] if len(steps) == 1 else f'({', '.join(steps)})', *(json.dumps(key, ensure_ascii=False) for key in item.path)])})"

    def text(self, item: Text) -> str:
        lines = [""]
        for part in item.parts:
            if isinstance(part, str):
                first, *rest = part.split("\n") if len(part) > 60 else [part]
                lines[-1] += _inner(first)
                for line in rest:
                    lines[-1] += "\\n"
                    lines.append(_inner(line))
            else:
                lines[-1] += "{" + self.value(part) + "}"
        lines = [line for line in lines if line] or [""]
        return f'f"{lines[0]}"' if len(lines) == 1 else "(\n" + "".join(f'    f"{line}"\n' for line in lines) + ")"

    def path(self, item: Text, http: bool) -> str:
        if all(isinstance(part, str) for part in item.parts):
            return json.dumps("".join(map(str, item.parts)), ensure_ascii=False)
        return 'f"' + "".join(_inner(part) if isinstance(part, str) else "{" + (f"quote(str({self.value(part)}), safe='')" if http else self.value(part)) + "}" for part in item.parts) + '"'

    def condition(self, item: Condition, inside: bool = False) -> str:
        if isinstance(item, bool):
            return str(item)
        if isinstance(item, Unknown):
            return self.gaps[item.text]
        if isinstance(item, Logic):
            if item.op == "not":
                return f"not {self.condition(item.parts[0], True)}"
            found = f" {item.op} ".join(self.condition(part, True) for part in item.parts)
            return f"({found})" if inside else found
        left, right = self.value(item.left), self.value(item.right)
        match item.op:
            case "exists":
                return self.ref(item.left, "has") if isinstance(item.left, Ref) and VARS not in item.left.sources else f"({left} is not None)"
            case "empty":
                found = f"({self.ref(item.left, 'has')} and {left})" if isinstance(item.left, Ref) and VARS not in item.left.sources else left
                return f"(not {found})" if inside else f"not {found}"
            case "true":
                return f"({left} in (True, \"true\"))" if inside else f'{left} in (True, "true")'
            case "contains":
                found = f"{right} in {left}"
            case "starts":
                return f"str({left}).startswith({right})"
            case "ends":
                return f"str({left}).endswith({right})"
            case "matches":
                found = f"re.search({right}, str({left})) is not None"
            case _ if item.op in NUMBERS and not isinstance(item.right, str):
                found = f"float({left}) {item.op} {right if isinstance(item.right, (int, float)) else f'float({right})'}"
            case _:
                found = f"{left} {item.op} {right}"
        return f"({found})" if inside else found


def _conditions(condition: Any) -> list[Any]:
    """The parts of a condition that are a condition of their own, and not a value."""
    return [item for part in condition.parts for item in _conditions(part)] if isinstance(condition, Logic) else [condition]


def _nested(old: Any, path: tuple[str | int, ...], sample: Any) -> Any:
    """Put an example at this place. A value that is there stays, because the first one is the most exact one."""
    if not path:
        return sample if old is None else old
    key, rest = path[0], path[1:]
    if isinstance(key, int):
        rows = old if isinstance(old, list) else []
        rows = [*rows, *[None] * (key + 1 - len(rows))]
        rows[key] = _nested(rows[key], rest, sample)
        return [_nested(row, rest, sample) for row in rows]
    table = old if isinstance(old, dict) else {}
    return {**table, key: _nested(table.get(key), rest, sample)}


def _merged(one: Any, two: Any) -> Any:
    if isinstance(one, dict) and isinstance(two, dict):
        return {**two, **{key: _merged(value, two[key]) if key in two else value for key, value in one.items()}}
    return one if one not in ({}, None) else two


def _typed(kind: str, sample: Any) -> Any:
    """An example with the type of the field."""
    plain: dict[str, tuple[type, Any]] = {"str": (str, "example"), "int": (int, 1), "float": (float, 1.0), "bool": (bool, True), "list[Any]": (list, ["example"]), "dict[str, Any]": (dict, {})}
    if kind not in plain:
        return "example" if sample is None else sample
    return sample if isinstance(sample, plain[kind][0]) else plain[kind][1]


def _class(step: Step) -> str:
    return "".join(part.capitalize() for part in step.id.split("_")) + "Answer"


def _slug(name: str) -> str:
    from .ir import identifier

    return identifier(name, "workflow").replace("_", "-")


def _plain(source: str, size: int = 120) -> str:
    """One line for a comment or a docstring. It cannot end one."""
    line = " ".join("".join(character if character.isprintable() else " " for character in source).split()).replace("\\", "/").replace('"', "'")
    return line if len(line) <= size else line[:size].rstrip() + "..."


def _inner(source: str) -> str:
    return json.dumps(source, ensure_ascii=False)[1:-1].replace("{", "{{").replace("}", "}}")


def _long(source: str) -> str:
    lines = source.split("\n")
    if len(source) <= WIDTH - 30 or len(lines) == 1:
        return json.dumps(source, ensure_ascii=False)
    return "(\n" + "".join(f"    {json.dumps(line + (chr(10) if number < len(lines) - 1 else ''), ensure_ascii=False)}\n" for number, line in enumerate(lines) if line or number < len(lines) - 1) + ")"


def _block(start: str, rows: list[str], end: str) -> str:
    line = start + ", ".join(rows) + end
    return line if len(line) <= 100 and "\n" not in line else start + "\n" + "".join("    " + row.replace("\n", "\n    ") + ",\n" for row in rows) + end


def _key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else _toml(name)


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_key(str(key))} = {_toml(item)}" for key, item in value.items() if item is not None) + " }" if value else "{}"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(item) for item in value if item is not None) + "]"
    return '""' if value is None else str(value)


def safe(path: str) -> str:
    """A path of a file below the output folder."""
    found = PurePosixPath(path.replace("\\", "/"))
    if found.is_absolute() or ".." in found.parts or found.suffix != ".toml" or re.match(r"[A-Za-z]:", path) or not found.name:
        raise ValueError(f"{path} must be a .toml file below the output folder")
    return str(found)


__all__ = ["NOWHERE", "files", "parts", "safe"]
