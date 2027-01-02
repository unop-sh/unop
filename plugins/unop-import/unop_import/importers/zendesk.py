"""Zendesk: triggers and automations, as its API gives them."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft
from ..expressions import dotted, template
from ..ir import EVENT, Condition, Logic, Manual, Operator, Ref, Step, Test, Unknown, Value

TESTS: dict[str, Operator] = {"is": "==", "is_not": "!=", "value": "==", "includes": "contains", "greater_than": ">", "less_than": "<", "present": "exists"}
FIELDS = {"status", "priority", "type", "assignee_id", "group_id", "brand_id", "ticket_form_id", "subject", "custom_status_id"}


def detect(data: Any) -> bool:
    rows = data.get("triggers") or data.get("automations") or [row for key in ("trigger", "automation") if (row := data.get(key))]
    return isinstance(rows, list) and bool(rows) and all(isinstance(row, dict) and "conditions" in row and isinstance(row.get("actions"), list) for row in rows)


def split(data: Any) -> Iterable[tuple[str, Any]]:
    rows = [(row, kind) for kind in ("trigger", "automation") for row in [*(data.get(f"{kind}s") or []), *([data[kind]] if kind in data else [])]]
    return [(str(row.get("title") or ""), (row, kind)) for row, kind in rows]


def read(data: Any, draft: Draft) -> None:
    row, kind = data
    node = draft.node(row.get("title") or kind, kind)
    trigger = draft.trigger(node, "cron", "Zendesk looks one time each hour", "0 * * * *") if kind == "automation" else draft.trigger(node, "webhook", "Make a webhook in Zendesk that sends the ticket: {\"ticket\": {...}}")
    if kind == "automation":
        draft.flow.manual_items.append(Manual(node.label, "An automation looks at all tickets. Search them in a first step, with GET /api/v2/search.json"))
    if row.get("active") is False:
        draft.flow.notes.append("This rule is off in the source")
    ends: Step | None = None
    tests: dict[str, list[Condition]] = {}
    for word in ("all", "any"):
        for item in (row.get("conditions") or {}).get(word) or []:
            draft.part(draft.node(f"{item.get('field')} {item.get('operator')} {item.get('value')}", "condition"), "a condition of the first step")
            tests.setdefault(word, []).append(_test(item))
    if tests:
        groups = [group[0] if len(group) == 1 else Logic("and" if word == "all" else "or", tuple(group)) for word, group in tests.items()]
        ends = draft.step(draft.node("Conditions", "conditions"), "choose", cases=[("true", groups[0] if len(groups) == 1 else Logic("and", tuple(groups)))])
    change: dict[str, Any] = {}
    steps: list[Step | None] = []
    for item in row["actions"]:
        field, value = str(item.get("field")), item.get("value")
        action = draft.node(field.replace("_", " "), "action")
        name = field.removeprefix("ticket_fields_").removeprefix("custom_fields_")
        if field in FIELDS or name != field or field in ("comment_value", "comment_value_html", "set_tags"):
            if name != field:
                rows: Any = change.setdefault("custom_fields", [])
                rows.append({"id": int(name) if name.isdigit() else name, "value": _value(value)})
            elif field.startswith("comment"):
                change["comment"] = {"body" if field == "comment_value" else "html_body": _value(value[-1] if isinstance(value, list) else value)}
            else:
                change["tags" if field == "set_tags" else field] = str(value).split() if field == "set_tags" else _value(value)
            draft.part(action, "a part of the change of the ticket")
        elif field in ("notification_user", "notification_group") and isinstance(value, list) and len(value) > 2:
            to = {"requester_id": Ref((EVENT,), ("ticket", "requester", "email")), "assignee_id": Ref((EVENT,), ("ticket", "assignee", "email"))}.get(str(value[0]))
            steps.append(draft.action(action, "mail.send", {"to": to, "subject": _value(value[1]), "text": _value(value[2])}) if to else draft.manual(action, "The source has only the ID of the person", value))
        else:
            steps.append(draft.manual(action, "The source has only the ID of this target. Write a request to its address" if field.startswith("notification") else "unop-import does not know this action", value))
    if change:
        ticket: Value = Ref((EVENT,), ("ticket", "id"))
        steps.insert(0, draft.action(draft.node("Change the ticket", "actions"), "zendesk.update", {"ticket": ticket, "fields": change}))
    first = steps[0] if steps else None
    if ends:
        draft.link(ends, first, "true")
    draft.chain(steps)
    trigger.first = [item.id for item in (ends or first,) if item]


def _value(raw: Any) -> Value:
    return template(raw, _resolve) if isinstance(raw, str) else [_value(item) for item in raw] if isinstance(raw, list) else raw


def _resolve(source: str) -> Value:
    path = dotted(source)
    return Ref((EVENT,), path) if path and path[0] in ("ticket", "current_user", "satisfaction") else Unknown(source)


def _test(row: dict[str, Any]) -> Condition:
    field, word, value = str(row.get("field")), str(row.get("operator")), row.get("value")
    left = Ref((EVENT,), ("ticket", {"current_tags": "tags", "subject_includes_word": "subject", "update_type": "update_type"}.get(field, field)))
    if word in ("not_includes", "not_present"):
        return Logic("not", (_test({**row, "operator": word.removeprefix("not_").replace("includes", "includes")}),))
    if word not in TESTS or field.startswith(("custom_fields_", "ticket_fields_")) or re.search(r"_id$|^role$|^SOLVED|^NEW|^OPEN", field) and word not in ("is", "is_not"):
        return Unknown(f"{field} {word} {value}")
    if word == "includes" and isinstance(value, str) and " " in value:
        return Logic("or", tuple(Test("contains", left, item) for item in value.split()))
    return Test(TESTS[word], left, None if word == "present" else value)
