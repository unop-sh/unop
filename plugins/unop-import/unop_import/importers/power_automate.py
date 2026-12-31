"""Microsoft Power Automate and Azure Logic Apps: the Workflow Definition Language."""

import re
from collections.abc import Iterable
from functools import partial
from typing import Any

from ..draft import Draft, Login
from ..expressions import access, closing, divide, literal
from ..ir import EVENT, NOW, VARS, Condition, Either, Logic, Manual, Node, Operator, Ref, Step, Test, Unknown, Value, identifier, parts, text, unique
from ..ir import first as first_of

TESTS: dict[str, Operator] = {"equals": "==", "greater": ">", "greaterorequals": ">=", "less": "<", "lessorequals": "<=", "contains": "contains", "startswith": "starts", "endswith": "ends", "empty": "empty"}
type Ends = list[tuple[Step, str | None]]


def detect(data: Any) -> bool:
    found = _definition(data)
    return isinstance(found, dict) and isinstance(found.get("actions"), dict) and isinstance(found.get("triggers"), dict)


def _definition(data: Any) -> Any:
    inner = data.get("properties") or data
    return inner.get("definition") or (inner if "triggers" in inner and "actions" in inner else None)


def split(data: Any) -> Iterable[tuple[str, Any]]:
    inner = data.get("properties") or data
    return [(str(inner.get("displayName") or data.get("name") or ""), _definition(data))]


def read(data: Any, draft: Draft) -> None:
    flow = _Flow(draft)
    for name, row in (data.get("parameters") or {}).items():
        if not name.startswith("$"):
            draft.flow.vars[name] = draft.scrub.text(str(row.get("defaultValue", "example")), "parameters", name)
    triggers = []
    for name, row in data["triggers"].items():
        node, kind = draft.node(_title(name), row.get("type")), str(row.get("type", "")).lower()
        if kind == "recurrence":
            triggers.append(draft.trigger(node, "cron", "a schedule", *_cron(row.get("recurrence") or {})))
        elif kind == "request":
            triggers.append(draft.trigger(node, "manual" if row.get("kind") == "Button" else "webhook", "an HTTP request"))
        else:
            triggers.append(draft.trigger(node, kind, f"starts on an event: {(row.get('inputs') or {}).get('host', {}).get('operationId', kind)}"))
            draft.flow.manual_items.append(Manual(node.label, "unop has no trigger for this product. Let it send a webhook to unop-daemon, or use unop-cron"))
    flow.reserve(data["actions"])
    first, _ = flow.block(data["actions"], [])
    for trigger in triggers:
        trigger.first = first


class _Flow:
    def __init__(self, draft: Draft) -> None:
        self.draft = draft
        self.rows: dict[str, Node] = {}
        self.kinds: dict[str, str] = {}
        self.variables: dict[str, Ref] = {}

    def reserve(self, actions: dict[str, Any]) -> None:
        for name, row in actions.items():
            self.rows[name] = self.draft.node(_title(name), row.get("type"), name)
            self.kinds[name] = str(row.get("type", "")).lower()
            for inner in _inside(row):
                self.reserve(inner)

    def block(self, actions: dict[str, Any], ends: Ends) -> tuple[list[str], Ends]:
        """Convert the actions of one frame. Return its first steps and its open ends."""
        done: dict[str, Ends] = {}
        first: list[str] = []
        todo = dict(actions)
        while todo:
            ready = [name for name, row in todo.items() if all(before not in todo for before in row.get("runAfter") or {})] or list(todo)[:1]
            for name in ready:
                row = todo.pop(name)
                after = {before: states for before, states in (row.get("runAfter") or {}).items() if before in done}
                if after and not any(re.fullmatch("succeeded", str(state), re.I) for states in after.values() for state in states or ["Succeeded"]):
                    self.draft.manual(self.rows[name], "This part runs only after an error. In unop, a failed step stops the run and undoes its requests", row.get("inputs"), step=False)
                    for inner in _inside(row):
                        for key in inner:
                            self.draft.manual(self.rows[key], "A part that runs only after an error", inner[key].get("inputs"), step=False)
                    done[name] = []
                    continue
                start = [end for before in after for end in done[before]] if after else ends
                made, done[name] = self.action(name, row, start)
                if not after:
                    first += made
        used = {before for row in actions.values() for before in row.get("runAfter") or {} if done.get(before) is not None and any(done[name] for name, item in actions.items() if before in (item.get("runAfter") or {}))}
        return first, [end for name, found in done.items() if name not in used for end in found]

    def add(self, step: Step | None, ends: Ends) -> tuple[list[str], Ends]:
        if step is None:
            return [], ends
        for end, case in ends:
            self.draft.link(end, step, case)
        return [step.id], [(step, None)]

    def action(self, name: str, row: dict[str, Any], ends: Ends) -> tuple[list[str], Ends]:
        kind, node, draft = self.kinds[name], self.rows[name], self.draft
        given = row.get("inputs")
        if kind == "scope":
            draft.part(node, "a frame. Its actions are steps")
            return self.block(row.get("actions") or {}, ends)
        if kind in ("if", "switch"):
            step = draft.step(node, "choose")
            first, _ = self.add(step, ends)
            branches: list[tuple[str, Any]] = []
            if kind == "if":
                step.cases = [("true", self.condition(row.get("expression"))), ("false", True)]
                branches = [("true", row.get("actions") or {}), ("false", (row.get("else") or {}).get("actions") or {})]
            else:
                used: set[str] = set()
                for label, item in (row.get("cases") or {}).items():
                    case = unique(identifier(draft.scrub.text(label, node.label), "case"), used)
                    step.cases.append((case, Test("==", self.value(row.get("expression")), self.value(item.get("case")))))
                    branches.append((case, item.get("actions") or {}))
                step.cases.append(("otherwise", True))
                branches.append(("otherwise", (row.get("default") or {}).get("actions") or {}))
            found: Ends = []
            for case, actions in branches:
                found += self.block(actions, [(step, case)])[1] if actions else [(step, case)]
            return first, found
        if kind in ("foreach", "until"):
            step_ = draft.manual(node, "A loop. Write it as a for statement in this step. Its actions are in this report", {key: value for key, value in row.items() if key != "actions"})
            for inner in _inside(row):
                self.inner(inner)
            return self.add(step_, ends)
        if kind == "http" and isinstance(given, dict):
            headers = {key: self.value(value) for key, value in (given.get("headers") or {}).items()}
            query = {key: self.value(value) for key, value in (given.get("queries") or {}).items()}
            return self.add(draft.request(node, given.get("method"), self.value(given.get("uri", "")), headers=headers, query=query, body=self.value(given.get("body")), login=self.login(node, given.get("authentication"))), ends)
        if kind in ("compose", "parsejson"):
            value = given.get("content") if kind == "parsejson" and isinstance(given, dict) else given
            return self.add(draft.step(node, "set", fields={"value": draft.clean(self.value(value), node.label, "value")}), ends)
        if kind in ("initializevariable", "setvariable") and isinstance(given, dict):
            rows = given.get("variables") or [given]
            step = draft.step(node, "set", fields={str(item.get("name")): draft.clean(self.value(item.get("value", "")), node.label, str(item.get("name"))) for item in rows})
            for item in rows:
                old = self.variables.get(str(item.get("name")))
                self.variables[str(item.get("name"))] = Ref((*(old.sources if old else ()), step.id), (str(item.get("name")),))
            return self.add(step, ends)
        if kind == "response":
            draft.flow.manual_items.append(Manual(node.label, "unop-daemon answers a webhook at once, with the ID of the run. The caller does not get this answer"))
            return self.add(draft.step(node, "set", fields={"answer": draft.clean(self.value((given or {}).get("body")), node.label)}), ends)
        if kind == "terminate":
            draft.flow.manual_items.append(Manual(node.label, "The source ends the run here with a state. unop ends it with success: raise an error in this step for a failure"))
            step = draft.step(node, "set", fields={"state": (given or {}).get("runStatus", "Succeeded")})
            return self.add(step, ends)[0], []
        if kind in ("openapiconnection", "apiconnection", "openapiconnectionwebhook", "apiconnectionwebhook") and isinstance(given, dict):
            made = self.connector(node, given)
            if made and made.kind == "approve":
                return self.add(made, ends)[0], [(made, "granted"), (made, "denied")]
            return self.add(made, ends)
        why = "A pause. unop has no step that waits: use a trigger for the second part" if kind == "wait" else "unop-import does not know this action"
        return self.add(draft.manual(node, why, given if given is not None else row), ends)

    def inner(self, actions: dict[str, Any]) -> None:
        for name, row in actions.items():
            self.draft.manual(self.rows[name], "A part of a loop", row.get("inputs"), step=False)
            for inner in _inside(row):
                self.inner(inner)

    def login(self, node: Node, given: Any) -> Login:
        if not isinstance(given, dict):
            return Login(self.draft.secret("http_token", node, "authentication", who=given)) if given else Login()
        raw = next((str(given[key]) for key in ("password", "secret", "value", "pfx") if given.get(key)), "")
        if str(given.get("type", "")).lower() == "activedirectoryoauth":
            return Login(self.draft.secret("", node, "authentication", raw, oauth="microsoft", who=given))
        return Login(self.draft.secret("http_login" if given.get("password") else "http_token", node, "authentication", raw, who=given))

    def connector(self, node: Node, given: dict[str, Any]) -> Step | None:
        host = given.get("host") or {}
        api = str(host.get("apiId") or host.get("connectionName") or (host.get("connection") or {}).get("name") or host.get("connectionReferenceName") or "").lower()
        operation = str(host.get("operationId") or given.get("path") or "")
        rows: dict[str, Any] = {**(given.get("parameters") or {}), **{f"body/{key}": value for key, value in (given["body"].items() if isinstance(given.get("body"), dict) else ())}}
        found = {key.rpartition("/")[2].lower(): self.value(value) for key, value in rows.items()}
        of = partial(first_of, found)
        action = operation.lower()
        if "approval" in api or "approval" in action:
            step = self.draft.step(node, "approve", prompt=self.draft.clean(of("title", "webhookapprovalcreationinput/title") or node.label, node.label))
            step.cases = [("granted", True), ("denied", True)]
            return step
        if ("office365" in api or "outlook" in api or "smtp" in api or "sendmail" in api) and ("send" in action or "mail" in action):
            return self.draft.action(node, "mail.send", {"to": of("to"), "subject": of("subject"), "text": of("body", "text")})
        if "slack" in api and ("message" in action or "chat" in action):
            return self.draft.action(node, "slack.message", {"channel": of("channel"), "text": of("text")})
        if "teams" in api and "message" in action:
            return self.draft.action(node, "teams.message", {"team": of("groupid"), "channel": of("channelid"), "text": of("messagebody", "content")})
        if "jira" in api and "create" in action:
            return self.draft.action(node, "jira.issue", {"project": of("projectkey", "project"), "kind": of("issuetypeids", "issuetype") or "Task", "summary": of("summary"), "text": of("description")})
        if "github" in api and "issue" in action:
            return self.draft.action(node, "github.issue", {"owner": of("repositoryowner"), "repo": of("repositoryname"), "title": of("title"), "text": of("body")})
        if "service-now" in api and "create" in action:
            return self.draft.action(node, "servicenow.create", {"table": of("tabletype"), "fields": self.value(rows.get("body") or {key[5:]: value for key, value in rows.items() if key.startswith("body/")})})
        return self.draft.manual(node, "unop-import does not know this connector", given)

    # Expressions

    def value(self, raw: Any) -> Value:
        if isinstance(raw, dict):
            return {key: self.value(item) for key, item in raw.items()}
        if isinstance(raw, list):
            return [self.value(item) for item in raw]
        if not isinstance(raw, str):
            return raw  # type: ignore[no-any-return]
        if raw.startswith("@@"):
            return raw[1:]
        if raw.startswith("@") and not raw.startswith("@{"):
            return self.resolve(raw[1:])
        found: list[Any] = []
        at = 0
        while (left := raw.find("@{", at)) >= 0 and (right := closing(raw, left + 2, "}")) >= 0:
            found += [raw[at:left], *parts(self.resolve(raw[left + 2:right]))]
            at = right + 1
        return text(*found, raw[at:])

    def resolve(self, source: str) -> Value:
        source = source.strip()
        value = literal(source.replace("''", "\\'")) if source.startswith("'") else literal(source)
        if value is not ...:
            return value  # type: ignore[no-any-return]
        match = re.match(r"(\w+)\(", source)
        end = _bracket(source, match.end()) if match else -1
        if match is None or end < 0:
            return Unknown(source)
        name, rows, rest = match[1].lower(), [item.strip() for item in divide(source[match.end():end], ",") if item.strip()], access(source[end + 1:])
        if name in ("concat", "string") and end == len(source) - 1:
            found = [self.resolve(item) for item in rows]
            return Unknown(source) if any(isinstance(item, (dict, list)) for item in found) else text(*(part for item in found for part in parts(item)), *([""] if name == "concat" else []))
        if name == "coalesce" and rows and end == len(source) - 1:
            return Either(tuple(map(self.resolve, rows)))
        if name == "utcnow" and not rows:
            return Ref((NOW,))
        first = literal(rows[0]) if rows else ""
        if rest is None or len(rows) > 1 or not isinstance(first, str):
            return Unknown(source)
        rest = tuple(piece for item in rest for piece in (item.split("/") if isinstance(item, str) else (item,)))
        if name == "triggerbody":
            return Ref((EVENT,), rest)
        if name == "triggeroutputs" and rest[:1] == ("body",):
            return Ref((EVENT,), rest[1:])
        if name == "variables" and first in self.variables:
            ref = self.variables[first]
            return Ref(ref.sources, (*ref.path, *rest))
        if name == "parameters" and first in self.draft.flow.vars:
            return Ref((VARS,), (first, *rest))
        if name in ("body", "outputs") and first in self.rows:
            kind = self.kinds[first]
            if name == "outputs" and kind not in ("compose",):
                if rest[:1] != ("body",):
                    return Unknown(source)
                rest = rest[1:]
            return self.draft.ref(first, ("value", *rest) if kind in ("compose", "parsejson") else rest)
        return Unknown(source)

    def condition(self, raw: Any) -> Condition:
        if isinstance(raw, str):
            return self.word(raw.removeprefix("@"))
        if not isinstance(raw, dict) or len(raw) != 1:
            return Unknown(str(raw))
        [(name, rows)] = raw.items()
        low = name.lower()
        if low in ("and", "or") and isinstance(rows, list) and rows:
            return self.condition(rows[0]) if len(rows) == 1 else Logic("and" if low == "and" else "or", tuple(self.condition(row) for row in rows))
        if low == "not":
            return Logic("not", (self.condition(rows),))
        if low in TESTS and isinstance(rows, list) and rows:
            return Test(TESTS[low], self.value(rows[0]), self.value(rows[1]) if len(rows) > 1 else None)
        return Unknown(str(raw))

    def word(self, source: str) -> Condition:
        """equals(a, b) as a text."""
        match = re.fullmatch(r"(\w+)\((.*)\)", source.strip(), re.S)
        if match is None:
            return Unknown(source)
        low, rows = match[1].lower(), [item.strip() for item in divide(match[2], ",")]
        if low in ("and", "or", "not"):
            return Logic("not" if low == "not" else "or" if low == "or" else "and", tuple(self.word(row) for row in rows))
        return Test(TESTS[low], self.resolve(rows[0]), self.resolve(rows[1]) if len(rows) > 1 else None) if low in TESTS else Unknown(source)


def _bracket(source: str, at: int) -> int:
    """The place of the bracket that closes the one before at."""
    depth, sign = 1, False
    for place in range(at, len(source)):
        if source[place] == "'":
            sign = not sign
        elif not sign:
            depth += {"(": 1, ")": -1}.get(source[place], 0)
            if depth == 0:
                return place
    return -1


def _inside(row: dict[str, Any]) -> list[dict[str, Any]]:
    found = [row.get("actions"), (row.get("else") or {}).get("actions"), (row.get("default") or {}).get("actions"), *(case.get("actions") for case in (row.get("cases") or {}).values())]
    return [item for item in found if item]


def _title(name: str) -> str:
    return name.replace("_", " ")


def _cron(row: dict[str, Any]) -> tuple[str, str]:
    every, unit, at = int(row.get("interval") or 1), str(row.get("frequency", "Day")).lower(), row.get("schedule") or {}
    minute, hour = ",".join(map(str, at.get("minutes") or [0])), ",".join(map(str, at.get("hours") or [0]))
    zone = str(row.get("timeZone") or "")
    zone = zone if "/" in zone or zone == "UTC" else ""  # Windows has different names
    match unit:
        case "minute":
            return f"*/{every} * * * *", zone
        case "hour":
            return f"{minute} */{every} * * *", zone
        case "week":
            return f"{minute} {hour} * * {','.join(str(day)[:3].lower() for day in at.get('weekDays') or ['mon'])}", zone
        case "month":
            return f"{minute} {hour} {','.join(map(str, at.get('monthDays') or [1]))} * *", zone
    return f"{minute} {hour} {'*' if every == 1 else f'*/{every}'} * *", zone
