"""Make (Integromat): the blueprint of a scenario."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft, Login
from ..expressions import dotted, json_value, literal, template
from ..ir import EVENT, Condition, Logic, Manual, Operator, Ref, Step, Test, Unknown, Value, first

TESTS: dict[str, Operator] = {"equal": "==", "notequal": "!=", "greater": ">", "less": "<", "greaterorequal": ">=", "lessorequal": "<=", "contain": "contains", "startwith": "starts", "endwith": "ends", "pattern": "matches", "exist": "exists"}
NOT = {"notcontain": "contain", "notstartwith": "startwith", "notendwith": "endwith", "notpattern": "pattern", "notexist": "exist"}
KNOWN = {"slack": "slack.message", "github": "github.issue", "jira": "jira.issue", "google-email": "mail.send", "email": "mail.send", "microsoft-email": "mail.send", "google-sheets": "sheets.append", "discord": "discord.message",
         "hubspotcrm": "hubspot.contact", "airtable": "airtable.create", "notion": "notion.page"}


def detect(data: Any) -> bool:
    flow = data.get("flow") or (data.get("blueprint") or {}).get("flow") or ((data.get("response") or {}).get("blueprint") or {}).get("flow")
    return isinstance(flow, list) and bool(flow) and all("module" in item for item in flow)


def split(data: Any) -> Iterable[tuple[str, Any]]:
    data = (data.get("response") or data).get("blueprint") or data
    return [(str(data.get("name") or ""), data["flow"])]


def read(flow: Any, draft: Draft) -> None:
    _Scenario(draft).read(flow)


class _Scenario:
    def __init__(self, draft: Draft) -> None:
        self.draft = draft
        self.triggers: set[str] = set()
        self.kinds: dict[str, str] = {}

    def read(self, flow: list[dict[str, Any]]) -> None:
        kind = str(flow[0]["module"])
        rest = flow
        first = None
        if re.search(r"webhook|hook|watch|trigger|new|schedule", kind, re.I) and "respond" not in kind.lower():
            node = self.draft.node(_title(flow[0]), kind)
            first = self.draft.trigger(node, "webhook" if "hook" in kind.lower() else kind, "a webhook of Make" if "hook" in kind.lower() else f"starts on an event of {kind}")
            if first.kind != "webhook":
                self.draft.flow.manual_items.append(Manual(node.label, "unop has no trigger for this product. Let it send a webhook to unop-daemon, or use unop-cron"))
            self.triggers.add(str(flow[0].get("id")))
            rest = flow[1:]
        steps = self.draft.flow.steps
        self.walk(rest, [])
        if first and steps:
            first.first = [steps[0].id]

    def walk(self, flow: list[dict[str, Any]], ends: list[tuple[Step, str | None]]) -> None:
        for item in flow:
            if isinstance(item.get("filter"), dict) and item["filter"].get("conditions"):
                node = self.draft.node(item["filter"].get("name") or f"Filter before {_title(item)}", "filter")
                step = self.draft.step(node, "choose", cases=[("true", self.filter(item["filter"]["conditions"]))])
                for end, case in ends:
                    self.draft.link(end, step, case)
                ends = [(step, "true")]
            node = self.draft.node(_title(item), item["module"], str(item.get("id")))
            made = self.draft.step(node, "join") if item.get("routes") else self.module(node, item)
            if made is None:
                continue
            for end, case in ends:
                self.draft.link(end, made, case)
            ends = [(made, None)]
            for route in item.get("routes") or []:
                self.walk(route.get("flow") or [], [(made, None)])
            if item.get("onerror"):
                self.draft.flow.manual_items.append(Manual(node.label, "The source has an error handler here. In unop, a failed step stops the run and undoes its requests"))
                for part in item["onerror"]:
                    self.draft.manual(self.draft.node(_title(part), part.get("module")), "A part of an error handler", part.get("mapper"), step=False)

    def resolve(self, source: str) -> Value:
        path = dotted(re.sub(r"`([^`]*)`", r'["\1"]', source).replace('.["', '["'))
        if path is None and (match := re.match(r"(\d+)\.(.*)", source, re.S)):
            path = (match[1], *rest) if (rest := dotted(re.sub(r"\.?`([^`]*)`", r'["\1"]', match[2]).removeprefix(".")) or ()) else None
        if path is None or not re.fullmatch(r"\d+", str(path[0])):
            value = literal(source)
            return Unknown(source) if value is ... else value
        number, rest = str(path[0]), path[1:]
        if number in self.triggers:
            return Ref((EVENT,), rest)
        kind = self.kinds.get(number, "")
        if kind.startswith("http:"):
            return self.draft.ref(number, rest[1:]) if rest[:1] == ("data",) else Unknown(source)
        return self.draft.ref(number, rest)

    def value(self, raw: Any) -> Value:
        if isinstance(raw, dict):
            return {key: self.value(item) for key, item in raw.items()}
        if isinstance(raw, list):
            return [self.value(item) for item in raw]
        return template(raw, self.resolve) if isinstance(raw, str) else raw

    def filter(self, rows: list[list[dict[str, Any]]]) -> Condition:
        groups = [group[0] if len(group) == 1 else Logic("and", tuple(group)) for group in ([self.test(row) for row in rows_] for rows_ in rows) if group]
        return groups[0] if len(groups) == 1 else Logic("or", tuple(groups))

    def test(self, row: dict[str, Any]) -> Condition:
        kind, _, word = str(row.get("o", "exist")).partition(":")
        word = (word or kind).removesuffix(":ci")
        if word in NOT:
            return Logic("not", (self.test({**row, "o": f"{kind}:{NOT[word]}"}),))
        right = self.value(row.get("b"))
        if kind == "number" and isinstance(right, str) and re.fullmatch(r"-?\d+(\.\d+)?", right):
            right = float(right) if "." in right else int(right)
        return Test(TESTS[word], self.value(row.get("a")), None if word == "exist" else right) if word in TESTS else Unknown(f"{row.get('a')} {row.get('o')} {row.get('b')}")

    def module(self, node: Any, item: dict[str, Any]) -> Step | None:
        kind, given, draft = str(item["module"]), {**(item.get("parameters") or {}), **(item.get("mapper") or {})}, self.draft
        self.kinds[str(item.get("id"))] = kind
        app, _, name = kind.partition(":")
        low = name.lower()
        if app == "http" and "url" in given:
            headers = {str(row.get("name")): self.value(row.get("value", "")) for row in given.get("headers") or [] if row.get("name")}
            query = {str(row.get("name")): self.value(row.get("value", "")) for row in given.get("qs") or [] if row.get("name")}
            login = Login(draft.secret("http_login", node, "login", str(given.get("password") or given.get("authPass") or ""), who=[given.get(key) for key in ("authUser", "username", "password", "authPass")])) if "auth" in low or given.get("authUser") else Login()
            body = self.body(given.get("data")) if given.get("data") else None
            form = {str(row.get("key")): self.value(row.get("value")) for row in given.get("fields") or [] if row.get("key")}
            return draft.request(node, given.get("method") or "GET", self.value(given["url"]), headers=headers, query=query, body=body, form=form, login=login)
        if kind in ("util:SetVariable", "util:SetVariable2") and given.get("name"):
            return draft.step(node, "set", fields={str(given["name"]): draft.clean(self.value(given.get("value")), node.label, str(given["name"]))})
        if kind == "util:SetVariables":
            return draft.step(node, "set", fields={str(row.get("name")): draft.clean(self.value(row.get("value")), node.label, str(row.get("name"))) for row in given.get("variables") or []})
        if low == "webhookrespond":
            draft.flow.manual_items.append(Manual(node.label, "unop-daemon answers a webhook at once, with the ID of the run. The caller does not get this answer"))
            return draft.step(node, "set", fields={"answer": draft.clean(self.body(given.get("body")), node.label)})
        if app in KNOWN and re.search(r"create|send|add|post", low):
            def of(*keys: str) -> Any:
                return self.value(first(given, *keys))

            repo = str(given.get("repo") or given.get("repository") or "")
            owner = given.get("owner") or repo.rpartition("/")[0]
            row = of("values")
            return draft.action(node, KNOWN[app], {
                "channel": of("channel", "channelId"), "text": of("text", "body", "html", "content", "description", "message"), "to": of("to"), "subject": of("subject"), "summary": of("summary"), "title": of("title"),
                "project": of("project", "projectKey"), "kind": of("issueType", "issuetype") or "Task", "owner": self.value(owner), "repo": self.value(repo.rpartition("/")[2]), "document": of("spreadsheetId"), "sheet": of("sheetId", "sheetName"),
                "row": list(row.values()) if isinstance(row, dict) else row, "fields": of("properties", "fields", "record"), "base": of("base"), "table": of("table"), "database": of("database", "databaseId")})
        why = {"basicfeeder": "It makes one item from each part of a list. A step of unop runs one time: use a for statement", "basicaggregator": "It joins the items of a list. Write it in Python"}.get(low, "unop-import does not know this module")
        return draft.manual(node, why, given)

    def body(self, raw: Any) -> Value:
        found = self.value(raw)
        return json_value(found, raw) if isinstance(raw, str) and raw.strip()[:1] in ("{", "[") and not raw.startswith("{{") else found


def _title(item: dict[str, Any]) -> str:
    return str(((item.get("metadata") or {}).get("designer") or {}).get("name") or (item.get("metadata") or {}).get("name") or str(item.get("module", "module")).replace(":", " "))
