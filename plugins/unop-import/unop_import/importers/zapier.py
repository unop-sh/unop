"""Zapier: the export of a team, or one Zap."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft
from ..expressions import json_value, template
from ..ir import EVENT, Condition, Logic, Manual, Operator, Ref, Step, Test, Unknown, Value

TESTS: dict[str, Operator] = {"exact": "==", "iexact": "==", "equals": "==", "number_equals": "==", "notexact": "!=", "contains": "contains", "icontains": "contains", "startswith": "starts", "istartswith": "starts", "endswith": "ends",
                              "gt": ">", "lt": "<", "gte": ">=", "lte": "<=", "after": ">", "before": "<", "exists": "exists", "true": "true"}
NOT = {"notcontains": "contains", "noticontains": "icontains", "not_icontains": "icontains", "not_contains": "contains", "notexists": "exists", "not_exists": "exists", "false": "true", "not_iexact": "iexact", "not_exact": "exact"}


def detect(data: Any) -> bool:
    if isinstance(data.get("zaps"), list):
        return all("nodes" in zap for zap in data["zaps"])
    nodes = data.get("nodes")
    return isinstance(nodes, dict) and bool(nodes) and all("app" in node and "action" in node for node in nodes.values())


def split(data: Any) -> Iterable[tuple[str, Any]]:
    return [(str(zap.get("title") or ""), zap["nodes"]) for zap in (data["zaps"] if "zaps" in data else [data])]


def read(nodes: Any, draft: Draft) -> None:
    _Zap(nodes, draft).read()


class _Zap:
    def __init__(self, nodes: dict[str, Any], draft: Draft) -> None:
        self.draft = draft
        self.nodes = {str(node.get("id", key)): node for key, node in nodes.items()}
        self.roots = [key for key, node in self.nodes.items() if node.get("parent_id") in (None, "") or str(node["parent_id"]) not in self.nodes]

    def read(self) -> None:
        rows = {key: self.draft.node(_title(node), node["app"], key) for key, node in self.nodes.items()}
        steps: dict[str, Step | None] = {}
        for key, node in self.nodes.items():
            if key not in self.roots:
                steps[key] = self.convert(rows[key], node)
        for key, node in self.nodes.items():
            if (parent := steps.get(str(node.get("parent_id")))) and steps.get(key):
                self.draft.link(parent, steps[key], parent.cases[0][0] if parent.kind == "choose" else None)
        for key in self.roots:
            node, app = self.nodes[key], _app(self.nodes[key])
            if app == "schedule":
                trigger = self.draft.trigger(rows[key], "cron", str(node["action"]), _cron(node))
            else:
                trigger = self.draft.trigger(rows[key], "webhook" if app.startswith("webhook") else app, "a webhook of Zapier" if app.startswith("webhook") else f"starts on {node['action']} of {app}")
                if not app.startswith("webhook"):
                    self.draft.flow.manual_items.append(Manual(rows[key].label, "unop has no trigger for this product. Let it send a webhook to unop-daemon, or use unop-cron"))
            trigger.first = [step.id for child, step in steps.items() if step and str(self.nodes[child].get("parent_id")) == key]

    def resolve(self, source: str) -> Value:
        if match := re.fullmatch(r"=?(?:gives\[[\"'])?(\d+)(?:[\"']\])?(?:__)?(.*)", source, re.S):
            path = tuple(int(item) if item.isdigit() else item for item in (re.findall(r"\[[\"']?([^\]\"']+)[\"']?\]", match[2]) if match[2].startswith("[") else match[2].split("__")) if item)
            if match[1] in self.roots:
                return Ref((EVENT,), path)
            if match[1] in self.nodes:
                return self.draft.ref(match[1], path)
        return Unknown(source)

    def value(self, raw: Any) -> Value:
        if isinstance(raw, dict):
            return {key: self.value(item) for key, item in raw.items()}
        if isinstance(raw, list):
            return [self.value(item) for item in raw]
        return template(raw, self.resolve) if isinstance(raw, str) else raw

    def convert(self, row: Any, node: dict[str, Any]) -> Step | None:
        app, action, draft = _app(node), str(node["action"]).lower(), self.draft
        given: dict[str, Any] = node.get("params") or {}

        def of(*keys: str) -> Value:
            return next((self.value(given[key]) for key in keys if given.get(key) not in (None, "", [])), None)

        if app.startswith("filter") or "filter_criteria" in given or action == "filter":
            return draft.step(row, "choose", cases=[("true", self.filter(given.get("filter_criteria") or given.get("criteria") or []))])
        if app.startswith(("engine", "branching", "paths")):
            return draft.step(row, "join")
        if app.startswith("webhook"):
            method = {"post": "POST", "put": "PUT", "get": "GET", "custom_request": str(given.get("method") or "POST").upper()}.get(action, "POST")
            data = _pairs(given.get("data"))
            headers = _pairs(given.get("headers"))
            data = json_value(self.value(data), data) if isinstance(data, str) and data.strip()[:1] in ("{", "[") else self.value(data)
            form = data if given.get("payload_type") == "form" and isinstance(data, dict) else None
            return draft.request(row, method, self.value(given.get("url", "")), headers=self.value(headers) if isinstance(headers, dict) else {}, body=None if form or method == "GET" else data,  # type: ignore[arg-type]
                                 query=data if method == "GET" and isinstance(data, dict) else None, form=form)
        if app.startswith("slack") and "message" in action:
            return draft.action(row, "slack.message", {"channel": of("channel"), "text": of("text")})
        if app.startswith(("googlemail", "gmail", "email", "smtp", "microsoftoutlook")) and ("message" in action or "send" in action or "email" in action or action == "outbound"):
            return draft.action(row, "mail.send", {"to": of("to"), "subject": of("subject"), "text": of("body", "text", "message")})
        if app.startswith("googlesheets") and "row" in action and "add" in action:
            cells = {key: value for key, value in given.items() if key.startswith("COL$")}
            return draft.action(row, "sheets.append", {"document": of("spreadsheet"), "sheet": of("worksheet"), "row": [self.value(value) for value in cells.values()] or None})
        if app.startswith("jira") and "issue" in action and "create" in action:
            return draft.action(row, "jira.issue", {"project": of("project"), "kind": of("issuetype") or "Task", "summary": of("summary"), "text": of("description")})
        if app.startswith("github") and "issue" in action:
            owner, _, repo = str(given.get("repo") or "").rpartition("/")
            return draft.action(row, "github.issue", {"owner": owner, "repo": repo, "title": of("title"), "text": of("body")})
        if app.startswith("discord"):
            return draft.action(row, "discord.message", {"channel": of("channel"), "text": of("content", "text")})
        if app.startswith("todoist"):
            return draft.action(row, "todoist.create", {"text": of("content"), "project": of("project_id"), "details": of("note")})
        if app.startswith("code"):
            return draft.manual(row, "Code of the source. unop-import never converts or starts code: write it as Python in this step", given.get("code") or given)
        why = {"delay": "A pause. unop has no step that waits: use a trigger for the second part", "zapierformatter": "A change of a text or a number. Write it in Python", "formatter": "A change of a text or a number. Write it in Python"}
        return draft.manual(row, why.get(app, "unop-import does not know this app"), given)

    def filter(self, rows: Any) -> Condition:
        groups: dict[Any, list[Condition]] = {}
        for row in rows if isinstance(rows, list) else []:
            groups.setdefault(row.get("group", 0), []).append(self.test(row, str(row.get("match") or row.get("condition") or "")))
        found = [group[0] if len(group) == 1 else Logic("and", tuple(group)) for group in groups.values()]
        return Unknown("a filter without a condition") if not found else found[0] if len(found) == 1 else Logic("or", tuple(found))

    def test(self, row: dict[str, Any], word: str) -> Condition:
        if word in NOT:
            return Logic("not", (self.test(row, NOT[word]),))
        if word not in TESTS:
            return Unknown(f"{row.get('key')} {word} {row.get('value')}")
        key, right = str(row.get("key", "")), self.value(row.get("value"))
        if word in ("gt", "lt", "gte", "lte", "number_equals") and isinstance(right, str) and re.fullmatch(r"-?\d+(\.\d+)?", right):
            right = float(right) if "." in right else int(right)
        return Test(TESTS[word], self.value(key) if "{{" in key else self.resolve(key), None if word in ("exists", "true") else right)


def _app(node: dict[str, Any]) -> str:
    name = str(node["app"]).partition("@")[0]
    return re.sub(r"(?i)(?:v\d+)?(?:dev\d+)?(?:cli)?api$", "", name).lower()


def _title(node: dict[str, Any]) -> str:
    meta = node.get("meta") or {}
    return str(node.get("title") or meta.get("custom_title") or (meta.get("$editor") or {}).get("step_title") or f"{_app(node)} {node['action']}")


def _pairs(raw: Any) -> Any:
    """Zapier also writes a table as lines of name|value."""
    if isinstance(raw, str) and raw and all("|" in line for line in raw.strip().splitlines()):
        return {line.partition("|")[0].strip(): line.partition("|")[2].strip() for line in raw.strip().splitlines()}
    return raw


def _cron(node: dict[str, Any]) -> str:
    given = node.get("params") or {}
    hour = re.match(r"(\d{1,2})(?::(\d\d))?\s*(am|pm)?", str(given.get("time_of_day") or given.get("time") or "0").lower())
    at = (int(hour[1]) % 12 + 12 if hour[3] == "pm" else int(hour[1]) % 12 if hour[3] else int(hour[1])) if hour else 0
    minute = int(hour[2] or 0) if hour else 0
    action = str(node["action"]).lower()
    if "hour" in action:
        return "0 * * * *"
    day = given.get("day_of_week")
    return f"{minute} {at} * * {str(day)[:3].lower()}" if "week" in action and day else f"{minute} {at} {given.get('day_of_month') or 1} * *" if "month" in action else f"{minute} {at} * * *"
