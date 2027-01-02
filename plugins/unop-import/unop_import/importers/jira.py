"""Jira Automation: the export of one or all rules."""

from collections.abc import Iterable
from typing import Any

from ..draft import Draft
from ..expressions import dotted, json_value, template
from ..ir import EVENT, Condition, Logic, Node, Operator, Ref, Step, Test, Unknown, Value

TESTS: dict[str, Operator] = {"EQUALS": "==", "NOT_EQUALS": "!=", "GREATER_THAN": ">", "LESS_THAN": "<", "GREATER_THAN_OR_EQUAL": ">=", "LESS_THAN_OR_EQUAL": "<=", "CONTAINS": "contains", "STARTS_WITH": "starts",
                              "ENDS_WITH": "ends", "REGEX_MATCHES": "matches", "IS_EMPTY": "empty", "EMPTY": "empty"}
NOT = {"DOES_NOT_CONTAIN": "CONTAINS", "NOT_CONTAINS": "CONTAINS", "IS_NOT_EMPTY": "IS_EMPTY", "NOT_EMPTY": "IS_EMPTY", "DOES_NOT_START_WITH": "STARTS_WITH"}
TOP = {"key", "id", "self", "fields", "changelog"}  # the other names of an issue are below its fields


def detect(data: Any) -> bool:
    return isinstance(data.get("rules"), list) and all("trigger" in rule and "components" in rule for rule in data["rules"]) or "trigger" in data and isinstance(data.get("components"), list)


def split(data: Any) -> Iterable[tuple[str, Any]]:
    return [(str(rule.get("name") or ""), rule) for rule in (data["rules"] if "rules" in data else [data])]


def read(rule: Any, draft: Draft) -> None:
    _Rule(draft).read(rule)


class _Rule:
    def __init__(self, draft: Draft) -> None:
        self.draft, self.variables = draft, {}
        self.answer: Step | None = None  # the last request: {{webhookResponse}}

    variables: dict[str, Ref]

    def read(self, rule: Any) -> None:
        first = rule["trigger"]
        kind = str(first.get("type", ""))
        node = self.draft.node(_title(first), kind)
        value = first.get("value") or {}
        if "schedule" in kind:
            schedule = value.get("schedule") or value if isinstance(value, dict) else {}
            cron = str(schedule.get("cronExpression") or "0 0 * * *").replace("?", "*").split()
            trigger = self.draft.trigger(node, "cron", " ".join(cron), " ".join(cron[1:6] if len(cron) > 5 else cron))
        elif "manual" in kind:
            trigger = self.draft.trigger(node, "manual", "a person starts it")
        else:
            trigger = self.draft.trigger(node, "webhook", f"Jira sends {kind}. Make a webhook in the Jira administration for this event")
        steps = self.block(rule["components"], [])
        trigger.first = [steps] if steps else []

    def block(self, rows: Any, ends: list[tuple[Step, str | None]]) -> str | None:
        """Convert rows one after the other. ends: the open ends that lead to the first one, and later the ends of this block."""
        first = None
        for row in rows:
            before = len(self.draft.flow.steps)
            self.component(row, ends)
            if first is None and len(self.draft.flow.steps) > before:
                first = self.draft.flow.steps[before].id
        return first

    def add(self, step: Step | None, ends: list[tuple[Step, str | None]]) -> None:
        if step:
            for end, case in ends:
                self.draft.link(end, step, case)
            ends[:] = [(step, None)]

    def component(self, row: dict[str, Any], ends: list[tuple[Step, str | None]]) -> None:
        kind, value = str(row.get("type", "")), row.get("value")
        node = self.draft.node(_title(row), kind)
        if kind == "jira.condition.container.block":
            self.draft.part(node, "the frame of the branches below it")
            return self.branches(row.get("children") or [], ends)
        if row.get("component") == "CONDITION":
            step = self.draft.step(node, "choose", cases=[("true", self.condition(row))])
            self.add(step, ends)
            ends[:] = [(step, "true")]
            return self.children(row, ends)
        self.add(self.action(node, kind, value if isinstance(value, dict) else {"value": value}), ends)
        self.children(row, ends)

    def children(self, row: dict[str, Any], ends: list[tuple[Step, str | None]]) -> None:
        for child in row.get("children") or []:
            self.component(child, ends)
        for condition in row.get("conditions") or []:
            node = self.draft.node(_title(condition), condition.get("type"))
            self.draft.manual(node, "A condition of a branch of issues", condition, step=False)

    def branches(self, rows: list[dict[str, Any]], ends: list[tuple[Step, str | None]]) -> None:
        """If, else-if, and else. The conditions are in one step."""
        name = self.draft.node("Select the branch", "jira.condition.container.block")
        step = self.draft.step(name, "choose")
        self.add(step, ends)
        found: list[tuple[Step, str | None]] = []
        for number, row in enumerate(rows, 1):
            node = self.draft.node(_title(row), row.get("type"))
            tests = []
            for condition in row.get("conditions") or []:
                self.draft.part(self.draft.node(_title(condition), condition.get("type")), f"a condition of step {step.id}")
                tests.append(self.condition(condition))
            match = str((row.get("value") or {}).get("conditionMatchType", "ALL")).upper() if isinstance(row.get("value"), dict) else "ALL"
            case = f"branch_{number}" if tests else "otherwise"
            step.cases.append((case, (tests[0] if len(tests) == 1 else Logic("or" if match == "ANY" else "and", tuple(tests))) if tests else True))
            self.draft.part(node, f"the case {case} of step {step.id}")
            inner: list[tuple[Step, str | None]] = [(step, case)]
            self.block(row.get("children") or [], inner)
            found += inner
        if step.cases and step.cases[-1][1] is not True:
            step.cases.append(("otherwise", True))
            found.append((step, "otherwise"))
        ends[:] = found

    def resolve(self, source: str) -> Value:
        path = dotted(source)
        if path is None:
            return Unknown(source)
        head = str(path[0])
        if head in self.variables:
            found = self.variables[head]
            return Ref(found.sources, (*found.path, *path[1:]))
        if head == "webhookResponse" and self.answer:
            return Ref((self.answer.id,), path[2:]) if path[1:2] == ("body",) else Unknown(source)
        if head in ("issue", "triggerIssue"):
            return Ref((EVENT,), ("issue", *((() if len(path) < 2 or path[1] in TOP else ("fields",)) + path[1:])))
        return Ref((EVENT,), path) if head in ("comment", "user", "initiator", "webhookData", "changelog", "sprint", "version", "project") else Unknown(source)

    def value(self, raw: Any) -> Value:
        if isinstance(raw, dict):
            return {key: self.value(item) for key, item in raw.items()}
        if isinstance(raw, list):
            return [self.value(item) for item in raw]
        return template(raw, self.resolve) if isinstance(raw, str) else raw

    def condition(self, row: dict[str, Any]) -> Condition:
        value = row.get("value")
        if row.get("type") == "jira.comparator.condition" and isinstance(value, dict):
            return self.test(self.value(value.get("first")), str(value.get("operator")), self.value(value.get("second")))
        if row.get("type") == "jira.issue.condition" and isinstance(value, dict):
            field = str((value.get("selectedField") or {}).get("value", ""))
            other = value.get("compareValue") or {}
            by = {"NAME": "name", "ID": "id"}.get(str(other.get("type"))) if value.get("selectedFieldType", field) in ("status", "priority", "issuetype", "project", "resolution", "assignee", "reporter", "component") else None
            left = Ref((EVENT,), ("issue", "fields", field, *([by] if by else [])))
            if isinstance(other.get("value"), str) and not other.get("multiValue") and field:
                return self.test(left, str(value.get("comparison")), self.value(other["value"]))
        return Unknown(f"{row.get('type')}: {value}")

    def test(self, left: Value, word: str, right: Value) -> Condition:
        if word in NOT:
            return Logic("not", (self.test(left, NOT[word], right),))
        return Test(TESTS[word], left, None if TESTS[word] == "empty" else right) if word in TESTS else Unknown(f"{word}")

    def action(self, node: Node, kind: str, value: dict[str, Any]) -> Step | None:
        issue = Ref((EVENT,), ("issue", "key"))
        draft = self.draft
        if "outgoing.webhook" in kind:
            headers = {str(row.get("name")): self.value(row.get("value", "")) for row in value.get("headers") or [] if row.get("name")}
            for row in value.get("headers") or []:
                if row.get("headerSecure") and isinstance(row.get("value"), str):
                    draft.scrub.secret(row["value"], node.label, str(row.get("name")))
            body = json_value(self.value(value["customBody"]), value["customBody"]) if value.get("customBody") else Ref((EVENT,), ("issue",)) if value.get("sendIssue") else None
            step = draft.request(node, value.get("method") or "POST", self.value(value.get("url", "")), headers=headers, body=body)
            self.answer = step if step and step.kind == "request" else self.answer
            return step
        if kind in ("jira.issue.create", "jira.issue.edit"):
            fields = {str((row.get("field") or {}).get("value")): self.value(row.get("value")) for row in value.get("operations") or [] if row.get("type", "SET") == "SET"}
            fields = {name: {key: item for key, item in content.items() if key != "type"}.get("value") if isinstance(content, dict) and "value" in content else content for name, content in fields.items()}
            if kind == "jira.issue.edit":
                return draft.action(node, "jira.edit", {"issue": issue, "fields": fields or None})
            return draft.action(node, "jira.issue", {"project": fields.get("project"), "kind": fields.get("issuetype") or "Task", "summary": fields.get("summary"), "text": fields.get("description")})
        if kind == "jira.issue.comment":
            return draft.action(node, "jira.comment", {"issue": issue, "text": self.value(value.get("comment", ""))})
        if kind == "jira.issue.assign" and isinstance((value.get("assignee") or {}).get("value") if isinstance(value.get("assignee"), dict) else None, str):
            return draft.action(node, "jira.assign", {"issue": issue, "user": value["assignee"]["value"]})
        if "email" in kind:
            to = [self.value(row.get("value") if isinstance(row, dict) else row) for row in value.get("to") or []]
            return draft.action(node, "mail.send", {"to": to, "subject": self.value(value.get("subject")), "text": self.value(value.get("body") or value.get("htmlBody"))})
        if "slack" in kind:
            draft.scrub.secret(str(value.get("webhookUrl") or ""), node.label, "webhookUrl")
            return draft.action(node, "slack.message", {"channel": self.value(value.get("channel") or value.get("sendTo")), "text": self.value(value.get("message") or value.get("text"))})
        if kind == "jira.create.variable" or "create.variable" in kind:
            name = value.get("name")
            name = str(name.get("value") if isinstance(name, dict) else name)
            query = value.get("query")
            step = draft.step(node, "set", fields={"value": draft.clean(self.value(query.get("value") if isinstance(query, dict) else query), node.label, name)})
            self.variables[name] = Ref((step.id,), ("value",))
            return step
        if "log" in kind:
            message = value.get("message") or value.get("value")
            return draft.step(node, "set", fields={"log": draft.clean(self.value(message), node.label)})
        why = "This action needs an ID that only Jira knows: get it with GET /rest/api/3/issue/KEY/transitions" if "transition" in kind else "unop-import does not know this action"
        return draft.manual(node, why, value)


def _title(row: dict[str, Any]) -> str:
    value = row.get("value") if isinstance(row.get("value"), dict) else {}
    kind = str(row.get("type", "component"))
    return str(row.get("name") or (value or {}).get("title") or kind.removeprefix("jira.").replace(".", " ").replace(":", " "))
