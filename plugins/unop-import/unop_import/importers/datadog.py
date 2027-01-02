"""Datadog Workflow Automation: the JSON of the editor, or of its API."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft, Login
from ..expressions import dotted, template
from ..ir import EVENT, Condition, Logic, Manual, Node, Operator, Ref, Step, Test, Unknown, Value, first

TESTS: dict[str, Operator] = {"EQUAL": "==", "NOT_EQUAL": "!=", "GREATER_THAN": ">", "LESS_THAN": "<", "GREATER_THAN_OR_EQUAL_TO": ">=", "LESS_THAN_OR_EQUAL_TO": "<=", "CONTAINS": "contains", "STARTS_WITH": "starts",
                              "ENDS_WITH": "ends", "MATCHES": "matches", "IS_EMPTY": "empty"}


def _spec(data: Any) -> Any:
    inner = data.get("data") or data
    inner = inner.get("attributes") or inner
    return inner.get("spec") or inner


def detect(data: Any) -> bool:
    steps = _spec(data).get("steps")
    return isinstance(steps, list) and bool(steps) and all("actionId" in step for step in steps)


def split(data: Any) -> Iterable[tuple[str, Any]]:
    inner = data.get("data") or data
    inner = inner.get("attributes") or inner
    return [(str(inner.get("name") or ""), _spec(data))]


def read(spec: Any, draft: Draft) -> None:
    nodes: dict[str, tuple[Node, dict[str, Any]]] = {step["name"]: (draft.node(step["name"], step["actionId"], step["name"]), step) for step in spec["steps"]}
    kinds = {name: str(step["actionId"]) for name, (_, step) in nodes.items()}

    def resolve(source: str) -> Value:
        path = dotted(source)
        if not path:
            return Unknown(source)
        if path[0] == "Steps" and len(path) > 1:
            rest = path[2:]
            if "http.request" in kinds.get(str(path[1]), ""):
                return draft.ref(path[1], rest[1:]) if rest[:1] == ("body",) else Unknown(source)
            return draft.ref(path[1], rest)
        return Ref((EVENT,), path[1:] if path[0] == "Trigger" else ("source", *path[1:])) if path[0] in ("Trigger", "Source") else Unknown(source)

    def value(raw: Any) -> Value:
        if isinstance(raw, dict):
            return {key: value(item) for key, item in raw.items()}
        if isinstance(raw, list):
            return [value(item) for item in raw]
        return template(raw, resolve) if isinstance(raw, str) else raw

    steps = {name: _convert(draft, node, step, value) for name, (node, step) in nodes.items()}
    for name, (_, step) in nodes.items():
        made = steps[name]
        for edge in step.get("outboundEdges") or []:
            branch = str(edge.get("branchName") or "main")
            if made is None:
                continue
            if made.kind in ("choose", "approve"):
                case = next((case for case, _ in made.cases if case == branch.lower()), None)
                if case is None:
                    draft.flow.manual_items.append(Manual(name, f"The branch {branch} has no case"))
                    continue
                draft.link(made, steps.get(edge.get("nextStepName")), case)
            elif branch.lower() in ("error", "failure", "onerror"):
                draft.flow.manual_items.append(Manual(name, "The source has a branch for errors here. In unop, a failed step stops the run and undoes its requests"))
            else:
                draft.link(made, steps.get(edge.get("nextStepName")))
    targets = {edge.target for step in draft.flow.steps for edge in step.next}
    roots = [step.id for step in draft.flow.steps if step.id not in targets]
    for row in spec.get("triggers") or [{"apiTrigger": {}}]:
        kind = next((key for key in row if key.endswith("Trigger")), "trigger")
        node = draft.node(kind.removesuffix("Trigger") + " trigger", kind)
        given = row.get(kind) or {}
        if kind == "scheduleTrigger":
            rule = given.get("rruleExpressions") or given.get("rrule") or given.get("cron") or ""
            rule = str(rule[0] if isinstance(rule, list) else rule)
            trigger = draft.trigger(node, "cron", rule, _cron(rule))
        else:
            trigger = draft.trigger(node, "webhook", f"Datadog starts it: {kind}. Let a Datadog webhook call unop-daemon")
        names = row.get("startStepNames") or spec.get("startStepNames") or []
        trigger.first = [found.id for name in names if (found := steps.get(name))] or roots


def _convert(draft: Draft, node: Node, step: dict[str, Any], value: Any) -> Step | None:
    kind = str(step["actionId"]).removeprefix("com.datadoghq.")
    given = {str(row.get("name")): row.get("value") for row in step.get("parameters") or []}

    def of(*keys: str) -> Any:
        return value(first(given, *keys))

    if kind in ("http.request", "http"):
        headers = given.get("headers") or given.get("requestHeaders") or {}
        if isinstance(headers, list):
            headers = {str(row.get("key") or row.get("name")): row.get("value") for row in headers}
        query = given.get("urlParams") or {}
        query = {str(row.get("key") or row.get("name")): row.get("value") for row in query} if isinstance(query, list) else query
        login = Login(draft.secret("http_token", node, "connectionLabel", who=step["connectionLabel"])) if step.get("connectionLabel") else Login()
        body = given.get("body")
        return draft.request(node, given.get("verb") or given.get("method") or "GET", value(given.get("url", "")), headers={key: value(item) if isinstance(item, (str, int)) else str(item) for key, item in headers.items()},
                             query=value(query), body=value(body), login=login)
    if kind in ("core.if", "core.condition"):
        rows = [_test(row, value) for row in given.get("conditions") or []]
        test = rows[0] if len(rows) == 1 else Logic("or" if "OR" in str(given.get("joinOperator", "AND")).upper() else "and", tuple(rows)) if rows else Unknown("a condition without a test")
        return draft.step(node, "choose", cases=[("true", test), ("false", True)])
    if "approval" in kind or "decision" in kind:
        found = draft.step(node, "approve", prompt=draft.clean(of("text", "message", "prompt", "messageText") or node.label, node.label))
        names = [str(edge.get("branchName", "")).lower() for edge in step.get("outboundEdges") or []]
        yes = next((name for name in names if re.search(r"approv|yes|accept", name)), "granted")
        found.cases = [(yes, True), (next((name for name in names if name != yes), "denied"), True)]
        return found
    if kind.startswith("slack.") and "message" in kind:
        return draft.action(node, "slack.message", {"channel": of("channel"), "text": of("text", "message")})
    if kind.startswith("jira.") and "create" in kind:
        return draft.action(node, "jira.issue", {"project": of("projectKey", "project"), "kind": of("issueTypeName", "issueType") or "Task", "summary": of("summary"), "text": of("description")})
    if kind.startswith("github.") and "issue" in kind.lower() and "create" in kind.lower():
        owner, _, repo = str(given.get("repository") or "").rpartition("/")
        return draft.action(node, "github.issue", {"owner": owner, "repo": repo, "title": of("title"), "text": of("body")})
    if kind.startswith("servicenow.") and "create" in kind.lower():
        return draft.action(node, "servicenow.create", {"table": of("table") or "incident", "fields": of("fields", "record") or {key: value(item) for key, item in given.items() if key not in ("table", "connectionId")}})
    if "email" in kind:
        return draft.action(node, "mail.send", {"to": of("to", "recipients"), "subject": of("subject"), "text": of("body", "message")})
    if "func" in kind or "script" in given:
        return draft.manual(node, "Code of the source. unop-import never converts or starts code: write it as Python in this step", given.get("script") or given)
    return draft.manual(node, "A pause. unop has no step that waits: use a trigger for the second part" if "sleep" in kind else "unop-import does not know this action", given)


def _test(row: dict[str, Any], value: Any) -> Condition:
    word = str(row.get("comparisonOperator", "")).upper().removeprefix("OPERATOR_")
    if word.startswith(("NOT_", "IS_NOT_")) and word != "NOT_EQUAL":
        return Logic("not", (_test({**row, "comparisonOperator": word.replace("NOT_", "", 1)}, value),))
    if word not in TESTS:
        return Unknown(f"{row.get('leftValue')} {word} {row.get('rightValue')}")
    right = value(row.get("rightValue"))
    if TESTS[word] in (">", "<", ">=", "<=") and isinstance(right, str) and re.fullmatch(r"-?\d+(\.\d+)?", right):
        right = float(right) if "." in right else int(right)
    return Test(TESTS[word], value(row.get("leftValue")), None if word == "IS_EMPTY" else right)


def _cron(rule: str) -> str:
    """The usual parts of an RRULE."""
    if len(rule.split()) == 5 and "=" not in rule:
        return rule
    rows = dict(item.split("=", 1) for item in re.split(r"[;\n:]", rule) if "=" in item)
    minute, hour = rows.get("BYMINUTE", "0"), rows.get("BYHOUR", "0")
    days = ",".join({"MO": "mon", "TU": "tue", "WE": "wed", "TH": "thu", "FR": "fri", "SA": "sat", "SU": "sun"}.get(day, "mon") for day in rows["BYDAY"].split(",")) if rows.get("BYDAY") else "*"
    every = rows.get("INTERVAL", "1")
    match rows.get("FREQ", "DAILY"):
        case "MINUTELY":
            return f"*/{every} * * * *"
        case "HOURLY":
            return f"{minute} */{every} * * *"
        case "WEEKLY":
            return f"{minute} {hour} * * {days if days != '*' else 'mon'}"
        case "MONTHLY":
            return f"{minute} {hour} {rows.get('BYMONTHDAY', '1')} * *"
    return f"{minute} {hour} * * {days}"
