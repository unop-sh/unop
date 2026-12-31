"""Argo Workflows: Workflow, WorkflowTemplate, ClusterWorkflowTemplate, and CronWorkflow."""

import json
import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft
from ..expressions import comparison, dotted, literal, template
from ..ir import VARS, Condition, Manual, Ref, Step, Unknown, Value, parts

KINDS = {"Workflow", "WorkflowTemplate", "ClusterWorkflowTemplate", "CronWorkflow"}
MAX_CALLS = 500
MAX_PARTS = 1000  # of the value of one parameter
MAX_TEXT = 100_000
type Ends = list[tuple[Step, str | None]]


def detect(data: Any) -> bool:
    return data.get("kind") in KINDS and str(data.get("apiVersion", "")).startswith("argoproj.io/")


def split(data: Any) -> Iterable[tuple[str, Any]]:
    given = data.get("metadata") or {}
    return [(str(given.get("name") or given.get("generateName") or "").strip("-"), data)]


def read(data: Any, draft: Draft) -> None:
    spec = data["spec"]
    if data["kind"] == "CronWorkflow":
        rows = spec.get("schedules") or [spec.get("schedule")]
        trigger = draft.trigger(draft.node("schedule", "CronWorkflow"), "cron", ", ".join(map(str, rows)), str(rows[0]), str(spec.get("timezone") or ""))
        spec = spec["workflowSpec"]
    else:
        trigger = draft.trigger(draft.node(data["kind"], data["kind"]), "manual", "a person or a different program starts it")
    for row in (spec.get("arguments") or {}).get("parameters") or []:
        draft.flow.vars[str(row["name"])] = draft.scrub.text(str(row.get("value", "example")), "arguments", str(row["name"]))
    for key in ("onExit", "volumes", "volumeClaimTemplates"):
        if spec.get(key):
            draft.manual(draft.node(key, key), "unop has no equal for this key" if key != "onExit" else "A template that runs at the end, also after an error", spec[key], step=False)
    flow = _Templates(draft, {row["name"]: row for row in spec.get("templates") or []})
    for name, row in flow.templates.items():
        kind = next((key for key in ("steps", "dag", "container", "script", "suspend", "http", "resource", "containerSet", "data", "plugin") if key in row), "template")
        flow.nodes[name] = draft.node(f"template {name}", kind)
        draft.part(flow.nodes[name], "a template that nothing uses")
    first, _ = flow.call(str(spec.get("entrypoint") or next(iter(flow.templates))), str(spec.get("entrypoint")), {}, [], {})
    trigger.first = first


class _Templates:
    def __init__(self, draft: Draft, templates: dict[str, Any]) -> None:
        self.draft, self.templates, self.nodes, self.calls = draft, templates, {}, 0

    nodes: dict[str, Any]

    def call(self, template_: str, label: str, given: dict[str, Value], ends: Ends, names: dict[str, tuple[str, str]], level: int = 0) -> tuple[list[str], Ends]:
        """One use of a template: its first steps and its open ends."""
        self.calls += 1
        row = self.templates.get(template_)
        if row is None or level > 20 or self.calls > MAX_CALLS:
            node = self.draft.node(label, "template")
            return self.add(self.draft.manual(node, "A template of a different file" if row is None else "A template that uses itself"), ends)
        self.draft.part(self.nodes[template_], "its uses are steps")
        inputs = {str(item["name"]): item.get("value", item.get("default")) for item in (row.get("inputs") or {}).get("parameters") or []}
        scope = {name: given.get(name, value) for name, value in inputs.items()}
        if "steps" in row or "dag" in row:
            return self.group(row, scope, ends, level)
        return self.add(self.leaf(row, label, scope), ends)

    def add(self, step: Step | None, ends: Ends) -> tuple[list[str], Ends]:
        if step is None:
            return [], ends
        for end, case in ends:
            self.draft.link(end, step, case)
        return [step.id], [(step, "granted" if step.kind == "approve" else None)]

    def group(self, row: dict[str, Any], scope: dict[str, Value], ends: Ends, level: int) -> tuple[list[str], Ends]:
        outputs: dict[str, tuple[str, str]] = {}  # the name of a task -> its last step, and its kind
        first: list[str] = []
        rows = [[*items] if isinstance(items, list) else [items] for items in row["steps"]] if "steps" in row else [[item] for item in row["dag"].get("tasks") or []]
        done: dict[str, Ends] = {}
        for items in rows:
            found: Ends = []
            for item in items:
                name = str(item["name"])
                waits = item.get("dependencies") or re.findall(r"[A-Za-z][\w-]*", re.sub(r"\.\w+", "", str(item.get("depends") or "")))
                start = [end for wait in waits for end in done.get(wait, [])] if "dag" in row else ends
                resolve = self.resolver(scope, outputs)
                made: list[str] = []
                if item.get("when"):
                    node = self.draft.node(f"{name}: when", "when")
                    step = self.draft.step(node, "choose", cases=[("true", self.condition(str(item["when"]), resolve)), ("false", True)])
                    made, _ = self.add(step, start)
                    start = [(step, "true")]
                for key in ("withItems", "withParam", "withSequence"):
                    if key in item:
                        self.draft.flow.manual_items.append(Manual(name, "The source starts this task for each item of a list. unop runs it one time", json.dumps(self.draft.scrub.tree(item[key], name), default=str)))
                given = {str(part["name"]): self.value(part.get("value"), resolve) for part in (item.get("arguments") or {}).get("parameters") or []}
                before = len(self.draft.flow.steps)
                reference = item.get("templateRef") or {}
                own, out = self.call(str(item.get("template") or reference.get("name") or name), name, given, start, outputs, level + 1)
                if len(self.draft.flow.steps) > before:
                    last = self.draft.flow.steps[-1]
                    outputs[name] = (last.id, last.kind)
                if item.get("when"):
                    out = [*out, (step, "false")]
                if not waits and ("dag" in row or not first or items is rows[0]):
                    first += made or own
                done[name] = out
                found += out
            if "steps" in row:
                ends = found
        if "dag" in row:
            waited = {wait for items in rows for item in items for wait in item.get("dependencies") or re.findall(r"[A-Za-z][\w-]*", re.sub(r"\.\w+", "", str(item.get("depends") or "")))}
            ends = [end for name, found in done.items() if name not in waited for end in found]
        return first, ends

    def resolver(self, scope: dict[str, Value], outputs: dict[str, tuple[str, str]]) -> Any:
        done: dict[str, Value] = {}  # a parameter can use a different one many times

        def parameter(name: str, source: str) -> Value:
            if name not in done:
                done[name] = Unknown(source)  # for a parameter that uses itself
                found = self.value(scope[name], resolve)
                done[name] = found if len(parts(found)) <= MAX_PARTS and len(str(found)) <= MAX_TEXT else Unknown(source)
            return done[name]

        def resolve(source: str) -> Value:
            source = source.strip().removeprefix("{{").removesuffix("}}").strip()
            match dotted(source):
                case ("inputs", "parameters", str() as name) if name in scope:
                    value = scope[name]
                    return parameter(name, source) if isinstance(value, str) and "{{" in value else value
                case ("workflow", "parameters", str() as name):
                    self.draft.flow.vars.setdefault(name, "example")
                    return Ref((VARS,), (name,))
                case ("steps" | "tasks", str() as name, "outputs", "result", *rest) if name in outputs:
                    id, kind = outputs[name]
                    return Ref((id,), ("stdout",) if kind == "command" and not rest else tuple(rest))
            return Unknown(source)

        return resolve

    def value(self, raw: Any, resolve: Any) -> Value:
        return template(raw, resolve) if isinstance(raw, str) else raw

    def condition(self, source: str, resolve: Any) -> Condition:
        def item(part: str) -> Value:
            value = literal(part)
            return value if value is not ... else resolve(part) if "{{" in part else part.strip()

        return comparison(re.sub(r"""(["'])(\{\{.*?\}\})\1""", r"\2", source), item)

    def leaf(self, row: dict[str, Any], label: str, scope: dict[str, Value]) -> Step | None:
        node, draft, resolve = self.draft.node(label, next((key for key in ("container", "script", "suspend", "http", "resource") if key in row), "template")), self.draft, self.resolver(scope, {})
        for key in ("retryStrategy", "volumes", "sidecars", "initContainers", "synchronization"):
            if row.get(key):
                draft.flow.manual_items.append(Manual(node.label, f"unop has no equal for the key {key}", json.dumps(draft.scrub.tree(row[key], node.label), default=str)))
        if "suspend" in row:
            if (row["suspend"] or {}).get("duration"):
                return draft.manual(node, "A pause. unop has no step that waits: use a trigger for the second part", row["suspend"])
            step = draft.step(node, "approve", prompt=f"Continue after {node.label}?")
            step.cases = [("granted", True), ("denied", True)]
            return step
        if "http" in row:
            given = row["http"]
            headers = {str(item.get("name")): self.value(str(item.get("value") or ""), resolve) for item in given.get("headers") or [] if not item.get("valueFrom")}
            for item in given.get("headers") or []:
                if item.get("valueFrom"):
                    headers[str(item["name"])] = Unknown("a secret of the cluster")
            from ..expressions import json_value

            raw = given.get("body")
            return draft.request(node, given.get("method") or "GET", self.value(given.get("url", ""), resolve), headers=headers, body=json_value(self.value(raw, resolve), raw) if isinstance(raw, str) else None)
        if "container" in row or "script" in row:
            given = row.get("container") or row["script"]
            draft.flow.manual_items.append(Manual(node.label, "The source runs this in a container image. Install its programs on your server", str(given.get("image"))))
            for item in given.get("env") or []:
                draft.flow.manual_items.append(Manual(node.label, f"The script needs the variable {item.get('name')} on your server"))
            if "script" in row:
                words = [str(item) for item in given.get("command") or ["sh"]]
                source = str(given.get("source") or "")
                script = source if words[0].rpartition("/")[2] in ("sh", "bash", "ash") else f"{' '.join(words)} - <<'UNOP_END'\n{source}\nUNOP_END"
            else:
                items = [str(item) for item in [*(given.get("command") or []), *(given.get("args") or [])]]
                shell = len(items) > 2 and items[0].rpartition("/")[2] in ("sh", "bash") and re.fullmatch(r"-\w*c", items[1])
                script = "\n".join(items[2:]) if shell else " ".join(items)
            filled = self.value(script, resolve)
            return draft.command(node, "".join(part if isinstance(part, str) else "{{" + (part.text if isinstance(part, Unknown) else "the value " + ".".join(map(str, getattr(part, "path", ())))) + "}}" for part in parts(filled)))
        return draft.manual(node, "unop-import does not know this type of template. For a change in the cluster, see the plugin unop-k8s", row.get("resource") or {key: value for key, value in row.items() if key != "name"})
