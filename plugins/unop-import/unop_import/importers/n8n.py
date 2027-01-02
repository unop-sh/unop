"""n8n: one workflow, a list of them, or the answer of its API."""

import json
import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft, Login
from ..expressions import access, closing, either, joined, json_value, literal, template
from ..ir import EVENT, NOW, VARS, Condition, Logic, Node, Operator, Ref, Step, Test, Unknown, Value, identifier, parts, text, unique

THROUGH = {"if", "switch", "filter", "noop", "merge", "wait", "limit"}  # the data goes through without a change
MODEL = {"chainllm", "agent", "openai", "chainretrievalqa"}
TESTS: dict[str, Operator] = {"equals": "==", "equal": "==", "notequals": "!=", "notequal": "!=", "larger": ">", "gt": ">", "smaller": "<", "lt": "<", "largerequal": ">=", "gte": ">=", "smallerequal": "<=",
                              "lte": "<=", "contains": "contains", "startswith": "starts", "endswith": "ends", "regex": "matches", "exists": "exists", "isempty": "empty", "empty": "empty", "true": "true",
                              "after": ">", "before": "<"}
NOT = {"notcontains": "contains", "notstartswith": "startswith", "notendswith": "endswith", "notregex": "regex", "notexists": "exists", "isnotempty": "empty", "notempty": "empty", "false": "true"}


def detect(data: Any) -> bool:
    if isinstance(data, list):
        return bool(data) and all(detect(item) for item in data)
    if "workflowData" in data:
        return detect(data["workflowData"])
    if isinstance(data.get("data"), list) and data["data"]:
        return detect(data["data"])
    return isinstance(data.get("nodes"), list) and isinstance(data.get("connections"), dict) and all("type" in node and "name" in node for node in data["nodes"])


def split(data: Any) -> Iterable[tuple[str, Any]]:
    if isinstance(data, list):
        return [part for item in data for part in split(item)]
    if "workflowData" in data or isinstance(data.get("data"), list):
        return split(data.get("workflowData") or data["data"])
    return [(str(data.get("name") or ""), data)]


def read(data: Any, draft: Draft) -> None:
    _Workflow(data, draft).read()


class _Workflow:
    def __init__(self, data: Any, draft: Draft) -> None:
        self.draft = draft
        self.nodes: dict[str, Any] = {node["name"]: node for node in data["nodes"]}
        self.links: dict[str, list[list[str]]] = {}  # name -> for each output, the next names
        self.parents: dict[str, list[str]] = {}
        self.helps: dict[str, list[tuple[str, str]]] = {}  # name -> (name of a part, its kind)
        self.sub: dict[str, str] = {}
        for name, kinds in data["connections"].items():
            for kind, outputs in kinds.items():
                rows = [[row["node"] for row in output or [] if row.get("node") in self.nodes] for output in outputs or []]
                if kind == "main":
                    self.links[name] = rows
                    for row in rows:
                        for target in row:
                            self.parents.setdefault(target, []).append(name)
                else:
                    for target in (target for row in rows for target in row):
                        self.helps.setdefault(target, []).append((name, kind))
                        self.sub[name] = target
        self.rows: dict[str, Node] = {}
        self.steps: dict[str, Step | None] = {}

    def kind(self, name: str) -> str:
        return str(self.nodes[name]["type"]).rpartition(".")[2].lower()

    def is_trigger(self, name: str) -> bool:
        return self.kind(name).endswith("trigger") or self.kind(name) in ("webhook", "start", "cron", "interval")

    def read(self) -> None:
        for name, node in self.nodes.items():
            self.rows[name] = self.draft.node(name, node["type"], name)
        for name in self.nodes:
            if name in self.sub:
                self.help(name)
            elif self.kind(name) == "stickynote":
                self.draft.note(self.rows[name], str(self.nodes[name].get("parameters", {}).get("content", "")))
            elif self.is_trigger(name):
                self.trigger(name)
            else:
                self.steps[name] = self.convert(name)
        for name, outputs in self.links.items():
            step = self.steps.get(name)
            if step is None:
                continue
            for number, targets in enumerate(outputs):
                if step.kind != "choose" and number and targets and step.kind != "manual":
                    self.draft.flow.manual_items.append(_open(step, "The source has a branch for errors here. In unop, a failed step stops the run and undoes its requests"))
                    continue
                case = step.cases[number][0] if step.kind == "choose" and number < len(step.cases) else None
                if step.kind == "choose" and case is None:
                    continue
                for target in targets:
                    self.draft.link(step, self.steps.get(target), case)

    def trigger(self, name: str) -> None:
        node, kind, given = self.nodes[name], self.kind(name), self.nodes[name].get("parameters", {})
        row = self.rows[name]
        if node.get("disabled"):
            self.draft.note(row, f"The trigger {name} is off in the source")
            row.detail = "a trigger that is off in the source"
            return
        if kind == "webhook":
            trigger = self.draft.trigger(row, "webhook", f"{given.get('httpMethod', 'GET')} /{given.get('path', '')}")
        elif kind in ("scheduletrigger", "cron", "interval"):
            crons = _crons(given)
            trigger = self.draft.trigger(row, "cron", ", ".join(crons), crons[0])
            if len(crons) > 1:
                self.draft.flow.manual_items.append(_open(row, "The source has several schedules, and unop-cron has one", "\n".join(crons)))
        elif kind in ("manualtrigger", "start", "manualchattrigger", "executeworkflowtrigger"):
            trigger = self.draft.trigger(row, "manual", "a person or a different workflow starts it")
        else:
            trigger = self.draft.trigger(row, kind, f"starts on an event of {kind.removesuffix('trigger')}")
            self.draft.flow.manual_items.append(_open(row, "unop has no trigger for this product. Let it send a webhook to unop-daemon, or use unop-cron"))
        trigger.first = [self.draft.names[target] for outputs in self.links.get(name, []) for target in outputs if target not in self.sub]

    def help(self, name: str) -> None:
        """A part of an AI node: a model, a memory, a tool, and so on."""
        kind, given, row = self.kind(name), self.nodes[name].get("parameters", {}), self.rows[name]
        if kind.startswith("lm"):
            model = given.get("model") or given.get("modelName")
            self.draft.model(kind, model.get("value") if isinstance(model, dict) else model)
            self.draft.part(row, f"the model of {self.sub[name]}")
        elif kind == "outputparserstructured" and _fields(given):
            self.draft.part(row, f"the fields of the answer of {self.sub[name]}")
        else:
            why = {"tool": 'A tool of a model. Write it as a function with @wf.tool. See "unop docs workflow"', "memory": "A memory of a model. See the session plugins of unop",
                   }.get(next((word for word in ("tool", "memory") if word in kind), ""), "A part of an AI node that unop-import does not convert")
            self.draft.manual(row, why, given, step=False)

    # Data

    def source(self, name: str, path: tuple[str | int, ...], seen: dict[str, Value] | None = None) -> Value:
        """The step that made this value: a step that only selects does not change the data. seen: the result of each step that this search already has."""
        seen = {} if seen is None else seen
        if name not in seen:
            seen[name] = Unknown(f"the data of {name}")  # for a loop
            seen[name] = self._source(name, path, seen)
        return seen[name]

    def _source(self, name: str, path: tuple[str | int, ...], seen: dict[str, Value]) -> Value:
        if name not in self.nodes:
            return Unknown(f"the data of {name}")
        kind, node = self.kind(name), self.nodes[name]
        if self.is_trigger(name):
            if kind == "webhook":
                return Ref((EVENT,), path[1:]) if path[:1] == ("body",) else Unknown(f"$json.{'.'.join(map(str, path))} of the webhook. unop gives only the body")
            return Ref((EVENT,), path)
        own = self.draft.names[name]
        if kind == "set" and not node.get("disabled"):
            if not path or path[0] in _assigned(node) or not _keeps(node):
                return Ref((own,), path) if path or not _keeps(node) else Unknown(f"all data of {name}")
        elif kind in MODEL:
            path = path[2:] if path[:2] == ("message", "content") else path[1:] if path[:1] in (("text",), ("output",), ("response",)) else path
            return Ref((own,), ("output", *path))
        elif kind not in THROUGH and not node.get("disabled"):
            return Ref((own,), path)
        found = [self.source(parent, path, seen) for parent in dict.fromkeys(self.parents.get(name, []))]
        good = [item for item in found if isinstance(item, Ref)]
        if not good or len({item.path for item in good}) > 1:
            return next((item for item in found if isinstance(item, Unknown)), Unknown(f"the data before {name}"))
        return Ref(tuple(dict.fromkeys(source for item in good for source in item.sources)), good[0].path)

    def before(self, name: str, path: tuple[str | int, ...]) -> Value:
        """$json: the data of the nodes before this one."""
        found = [self.source(parent, path) for parent in dict.fromkeys(self.parents.get(name, []))]
        good = [item for item in found if isinstance(item, Ref)]
        if good and len({item.path for item in good}) == 1:
            return Ref(tuple(dict.fromkeys(source for item in good for source in item.sources)), good[0].path)
        return found[0] if found else Unknown(f"$json.{'.'.join(map(str, path))}")

    def resolve(self, name: str, source: str) -> Value:
        source = re.sub(r"/\*.*?\*/", "", source, flags=re.S).strip()
        value = literal(source)
        if value is not ...:
            return value  # type: ignore[no-any-return]
        if (match := re.fullmatch(r"JSON\.stringify\((.*?)(?:,\s*null,\s*\d+)?\)", source, re.S)) or (match := re.fullmatch(r"(.*)\.toJsonString\(\)", source, re.S)):
            inner = self.resolve(name, match[1])
            return Ref(inner.sources, inner.path, True) if isinstance(inner, Ref) else Unknown(source)
        if match := re.fullmatch(r"encodeURIComponent\((.*)\)", source, re.S):
            return self.resolve(name, match[1])  # each value in a path is encoded
        if match := re.fullmatch(r"""\(?\$\((["'])(.+?)\1\)\.isExecuted\s*\?\s*(\$\(\1\2\1\)[^?:]*?)\s*:\s*(.+?)\)?""", source, re.S):
            last, old = self.resolve(name, match[3]), self.resolve(name, match[4])
            return Ref((*old.sources, *last.sources), last.path) if isinstance(last, Ref) and isinstance(old, Ref) and last.path == old.path else Unknown(source)
        if source.startswith("(") and closing(source, 1, ")") == len(source) - 1:
            return self.resolve(name, source[1:-1])
        if (found := either(source, lambda part: self.resolve(name, part))) is not None:
            return found
        if (found := joined(source, lambda part: self.resolve(name, part))) is not None:
            return found
        if match := re.match(r"\$json\b|\$input\.(?:item|first\(\)|last\(\)|all\(\)\[0\])\.json\b|items\[0\]\.json\b", source):
            path = access(source[match.end():])
            return Unknown(source) if path is None else self.before(name, path)
        if match := re.match(r"""(?:\$node\[["'](.+?)["']\]|\$node\.(\w+)|\$\(["'](.+?)["']\)|\$items\(["'](.+?)["']\)\[0\])(?:\.item|\.first\(\)|\.last\(\)|\.all\(\)\[0\])?\.json\b""", source):
            path = access(source[match.end():])
            return Unknown(source) if path is None else self.source(next(item for item in match.groups() if item), path)
        if match := re.match(r"""\$item\(["']?0?["']?\)\.\$node(?=\[)""", source):
            return self.resolve(name, "$node" + source[match.end():])
        if source in ("$now", "$now.toISO()", "new Date().toISOString()"):
            return Ref((NOW,))
        if re.fullmatch(r"\$[^()+*?]+\.toString\(\)|\$\([^()]*\)[^()+*?]+\.toString\(\)", source):
            return self.resolve(name, source.removesuffix(".toString()"))
        if match := re.fullmatch(r"\$(?:vars|env)\.(\w+)", source):
            self.draft.flow.vars.setdefault(match[1], "example")
            return Ref((VARS,), (match[1],))
        return Unknown(source)

    def value(self, name: str, raw: Any) -> Value:
        """A parameter. Only a text with = at its start is an expression."""
        if isinstance(raw, str):
            return template(raw[1:], lambda source: self.resolve(name, source)) if raw.startswith("=") else raw
        if isinstance(raw, dict):
            if "__rl" in raw:
                return self.value(name, raw.get("value"))
            return {key: self.value(name, item) for key, item in raw.items()}
        return [self.value(name, item) for item in raw] if isinstance(raw, list) else raw

    def json(self, name: str, raw: Any) -> Value:
        """A JSON text with expressions in it."""
        if not isinstance(raw, str):
            return self.value(name, raw)
        return json_value(self.value(name, raw), raw)

    # Nodes

    def convert(self, name: str) -> Step | None:
        node, kind, row, draft = self.nodes[name], self.kind(name), self.rows[name], self.draft
        given: dict[str, Any] = node.get("parameters") or {}
        if node.get("disabled"):
            return draft.step(row, "join", note="Off in the source: this step does nothing")
        if kind == "httprequest":
            return self.http(name, given)
        if kind in ("if", "filter"):
            return draft.step(row, "choose", cases=[("true", self.condition(name, given))] + ([("false", True)] if kind == "if" else []))
        if kind == "switch":
            return self.switch(name, given)
        if kind == "set":
            return self.set(name, given)
        if kind in ("merge", "noop"):
            return draft.step(row, "join")
        if kind in MODEL:
            return self.model(name, given)
        if kind == "executecommand":
            return draft.command(row, str(given.get("command", "")).removeprefix("="))
        if kind == "respondtowebhook":
            draft.flow.manual_items.append(_open(row, "unop-daemon answers a webhook at once, with the ID of the run. The caller does not get this answer"))
            body = self.json(name, given.get("responseBody")) if given.get("respondWith", "firstIncomingItem") in ("json", "text") else None
            return draft.step(row, "set", fields={"answer": draft.clean(body, row.label, "answer")})
        if kind in ("code", "function", "functionitem"):
            return draft.manual(row, "Code of the source. unop-import never converts or starts code: write it as Python in this step", given.get("jsCode") or given.get("pythonCode") or given.get("functionCode") or given)
        return self.product(name, kind, given) or draft.manual(row, _why(kind), given)

    def login(self, name: str) -> Login:
        """The credentials of n8n have only a name in an export."""
        for kind, who in (self.nodes[name].get("credentials") or {}).items():
            if re.search(r"oauth", kind, re.I):
                return Login(self.draft.secret("", self.rows[name], f"credentials {kind}", oauth=re.sub(r"(?i)oauth2?(api)?|api$", "", kind) or "account", who=who))
            if re.search(r"queryauth|customauth", kind, re.I):
                self.draft.flow.manual_items.append(_open(self.rows[name], "This login puts its secret into the address. unop has only a login in a header"))
            elif re.search(r"httpheaderauth", kind, re.I):
                self.draft.flow.manual_items.append(_open(self.rows[name], "The export does not say which header has the secret. Set secret_header in the connection, if it is not Authorization"))
            elif re.search(r"basic", kind, re.I):
                self.draft.flow.manual_items.append(_open(self.rows[name], 'The secret must be the complete value "Basic <base64 of USER:PASSWORD>"'))
            return Login(self.draft.secret(re.sub(r"(?i)api$", "", kind) + "_token", self.rows[name], f"credentials {kind}", who=who))
        return Login()

    def http(self, name: str, given: dict[str, Any]) -> Step | None:
        def table(*keys: str) -> dict[str, Value]:
            for key in keys:
                rows = given.get(key)
                if isinstance(rows, dict) and (items := rows.get("parameters") or rows.get("parameter")):
                    return {str(item.get("name", "")): self.value(name, item.get("value", "")) for item in items if item.get("name")}
                if isinstance(rows, str) and isinstance(found := self.json(name, rows), dict):
                    return found
            return {}

        body: Value = None
        form = None
        rows = table("bodyParameters", "bodyParametersUi")
        kind = given.get("contentType") or given.get("bodyContentType") or "json"
        if raw := given.get("jsonBody") or given.get("bodyParametersJson"):
            body = self.json(name, raw)
        elif kind == "raw":
            body = Unknown(str(given.get("body", "")))
        elif rows:
            form, body = (rows, None) if "form" in kind else (None, rows)
            if kind == "multipart-form-data":
                form, body = None, Unknown("a form with files")
        return self.draft.request(self.rows[name], self.value(name, given.get("method") or given.get("requestMethod") or "GET"), self.value(name, given.get("url", "")),
                                  headers=table("headerParameters", "headerParametersUi", "jsonHeaders", "headerParametersJson"), query=table("queryParameters", "queryParametersUi", "jsonQuery", "queryParametersJson"),
                                  body=body, form=form, login=self.login(name))

    def condition(self, name: str, given: dict[str, Any]) -> Condition:
        rows = given.get("conditions") or {}
        if isinstance(rows.get("conditions"), list):  # version 2
            tests = [self.test(name, row.get("leftValue"), (row.get("operator") or {}).get("operation", ""), row.get("rightValue")) for row in rows["conditions"]]
            word = rows.get("combinator", "and")
        else:
            defaults = {"number": "smaller", "boolean": "equal", "string": "equal"}
            tests = [self.test(name, row.get("value1"), row.get("operation") or defaults.get(kind, "equal"), row.get("value2", True if kind == "boolean" else "")) for kind, items in rows.items()
                     if isinstance(items, list) for row in items]
            word = "or" if given.get("combineOperation") == "any" else "and"
        if not tests:
            return Unknown("an empty condition")
        return tests[0] if len(tests) == 1 else Logic("or" if word == "or" else "and", tuple(tests))

    def test(self, name: str, left: Any, operation: str, right: Any) -> Condition:
        low = operation.lower()
        if low in NOT:
            return Logic("not", (self.test(name, left, NOT[low], right),))
        one, two = self.value(name, left), self.value(name, right)
        if low not in TESTS or isinstance(two, str) and low in ("gt", "lt", "gte", "lte", "larger", "smaller") and not re.fullmatch(r"-?\d+(?:\.\d+)?", two):
            return Unknown(f"{left} {operation} {right}")
        if isinstance(two, str) and low in ("gt", "lt", "gte", "lte", "larger", "smaller", "largerequal", "smallerequal"):
            two = float(two) if "." in two else int(two)
        return Test(TESTS[low], one, None if TESTS[low] in ("exists", "empty", "true") else two)

    def switch(self, name: str, given: dict[str, Any]) -> Step | None:
        row, rules = self.rows[name], given.get("rules") or {}
        used: set[str] = set()
        cases: list[tuple[str, Condition]] = []
        if given.get("mode") == "expression" or not (items := rules.get("values") or rules.get("rules")):
            return self.draft.manual(row, "This switch computes the number of its output", given)
        for number, item in enumerate(items):
            test = self.condition(name, item) if "conditions" in item else self.test(name, given.get("value1"), item.get("operation") or "equal", item.get("value2"))
            cases.append((unique(identifier(self.draft.scrub.text(str(item.get("outputKey") or item.get("value2") or number + 1), row.label), "case"), used), test))
        if (given.get("options") or {}).get("fallbackOutput") == "extra" or isinstance(given.get("fallbackOutput"), int) and given["fallbackOutput"] >= len(cases):
            cases.append(("otherwise", True))
        if (given.get("options") or {}).get("allMatchingOutputs"):
            self.draft.flow.manual_items.append(_open(row, "In the source, several outputs can apply at the same time. In unop, the first one applies"))
        return self.draft.step(row, "choose", cases=cases)

    def set(self, name: str, given: dict[str, Any]) -> Step:
        fields: dict[str, Any] = {}
        if given.get("mode") == "raw" or "jsonOutput" in given:
            return self.draft.step(self.rows[name], "set", fields=self.draft.clean(self.json(name, given.get("jsonOutput", "{}")), name))
        for key, raw, kind in _rows(given):
            value = self.json(name, raw) if kind in ("object", "array") and isinstance(raw, str) else self.value(name, raw)
            if isinstance(value, str) and kind == "number" and re.fullmatch(r"-?\d+(\.\d+)?", value):
                value = float(value) if "." in value else int(value)
            table = fields
            *outer, last = key.split(".") if not (given.get("options") or {}).get("dotNotation") is False else [key]
            for part in outer:
                table = table.setdefault(part, {}) if isinstance(table.get(part, {}), dict) else table
            table[last] = self.draft.clean(value, self.rows[name].label, last)
        return self.draft.step(self.rows[name], "set", fields=fields)

    def model(self, name: str, given: dict[str, Any]) -> Step | None:
        kind, row = self.kind(name), self.rows[name]
        options = given.get("options") or {}
        prompt: list[Any] = []
        if kind == "openai":
            if given.get("resource", "text") not in ("text", "chat") or given.get("operation", "message") not in ("message", "complete") or "messages" not in given:
                return self.draft.manual(row, "An operation of a model that is not a text", given)
            model = given.get("modelId") or given.get("model")
            self.draft.model("openai", model.get("value") if isinstance(model, dict) else model)
            texts = [(item.get("role", ""), item.get("content", "")) for item in given["messages"].get("values", [])]
        else:
            texts = [("system", options["systemMessage"])] if options.get("systemMessage") else []
            texts += [("system", item.get("message", "")) for item in (given.get("messages") or {}).get("messageValues", [])]
            asked = given.get("text") or given.get("prompt")
            texts.append(("user", asked if asked and given.get("promptType") != "auto" else "={{ $json.chatInput }}"))
        for number, (_, content) in enumerate(texts):
            prompt += (["\n\n"] if number else []) + list(parts(self.value(name, content)))
        if self.draft.flow.runner is None and not any(kind.startswith("ai_languageModel") for _, kind in self.helps.get(name, [])):
            self.draft.model("", None)
        answer = next((_fields(self.nodes[part].get("parameters") or {}) for part, _ in self.helps.get(name, []) if self.kind(part) == "outputparserstructured"), {})
        return self.draft.step(row, "agent", prompt=self.draft.clean(text(*prompt), row.label, "prompt"), answer=answer)

    def product(self, name: str, kind: str, given: dict[str, Any]) -> Step | None:
        def of(*keys: str) -> Value:
            return next((self.value(name, given[key]) for key in keys if given.get(key) not in (None, "")), None)

        operation, resource, draft, row = str(given.get("operation") or ""), str(given.get("resource") or ""), self.draft, self.rows[name]
        login = self.login(name) if kind in ("slack", "github", "todoist", "discord", "jira", "googlesheets", "notion", "airtable", "twilio", "servicenow", "hubspot", "zendesk") else Login()
        fields = of("fields", "additionalFields", "columns")
        if kind == "slack" and resource in ("", "message") and operation in ("", "post", "send"):
            return draft.action(row, "slack.message", {"channel": of("channel", "channelId"), "text": of("text")}, login)
        if kind == "discord" and operation in ("", "send") and given.get("channelId"):
            return draft.action(row, "discord.message", {"channel": of("channelId"), "text": of("content")}, login)
        if kind == "jira" and resource in ("", "issue") and operation in ("", "create"):
            return draft.action(row, "jira.issue", {"project": of("project"), "kind": of("issueType"), "summary": of("summary"), "text": (of("additionalFields") or {}).get("description")}, login)  # type: ignore[union-attr]
        if kind == "github":
            place = {"owner": of("owner"), "repo": of("repository")}
            if resource in ("", "issue") and operation in ("", "create"):
                return draft.action(row, "github.issue", place | {"title": of("title"), "text": of("body")}, login)
            if resource == "issue" and operation == "createComment":
                return draft.action(row, "github.comment", place | {"issue": of("issueNumber"), "text": of("body")}, login)
            if resource == "file" and operation == "get":
                return draft.action(row, "github.file", place | {"file": of("filePath")}, login)
        if kind == "todoist" and resource in ("", "task"):
            if operation in ("", "create"):
                return draft.action(row, "todoist.create", {"text": of("content"), "project": of("project"), "details": (of("options") or {}).get("description")}, login)  # type: ignore[union-attr]
            if operation == "getAll":
                filters: Any = of("filters") or {}
                return draft.action(row, "todoist.list", {"project": filters.get("projectId"), "label": filters.get("labelId")}, login)
            if operation == "close":
                return draft.action(row, "todoist.close", {"task": of("taskId")}, login)
        if kind == "googlesheets" and operation in ("read", ""):
            return draft.action(row, "sheets.read", {"document": of("documentId", "sheetId"), "sheet": of("sheetName", "range")}, login)
        if kind == "airtable" and operation == "create":
            return draft.action(row, "airtable.create", {"base": of("base"), "table": of("table"), "fields": fields.get("value") if isinstance(fields, dict) else None}, login)
        if kind in ("gmail", "emailsend", "microsoftoutlook") and operation in ("", "send"):
            return draft.action(row, "mail.send", {"to": of("sendTo", "toEmail", "toRecipients", "toList"), "subject": of("subject"), "text": of("message", "text", "html", "bodyContent")})
        if kind == "zendesk" and operation in ("", "create") and resource in ("", "ticket"):
            return draft.action(row, "zendesk.create", {"fields": {"comment": {"body": of("description")}}}, login)
        return None


def _open(item: Any, why: str, source: str = "") -> Any:
    from ..ir import Manual

    return Manual(item.label, why, source)


def _why(kind: str) -> str:
    return {"splitinbatches": "A loop. Write it as a for statement in one step", "splitout": "It makes one item from each part of a list. A step of unop runs one time: use a for statement",
            "aggregate": "It joins the items of a list. Write it in Python", "telegram": "Telegram has its secret in the address, and unop permits a secret only in a header",
            "executeworkflow": "A different workflow. Import it too, then call it with ctx.subflow. See 'unop docs flow'", "wait": "A pause. unop has no step that waits: use a trigger for the second part",
            }.get(kind, "unop-import does not know this node. Write it as a request, or in Python")


def _crons(given: dict[str, Any]) -> list[str]:
    """The rules of the schedule as cron lines."""
    found = []
    for row in (given.get("rule") or {}).get("interval") or (given.get("triggerTimes") or {}).get("item") or [given]:
        minute, hour = row.get("triggerAtMinute", row.get("minute", 0)), row.get("triggerAtHour", row.get("hour", 0))
        kind = row.get("field") or {"everyMinute": "minutes", "everyHour": "hours", "everyWeek": "weeks", "everyMonth": "months", "everyX": row.get("unit", "hours")}.get(row.get("mode"), "days")
        match kind:
            case "cronExpression":
                items = str(row.get("expression", "0 0 * * *")).split()
                found.append(" ".join(items[-5:]))
            case "minutes":
                found.append(f"*/{row.get('minutesInterval') or 1} * * * *")
            case "hours":
                found.append(f"{minute} */{row.get('hoursInterval') or 1} * * *")
            case "weeks":
                found.append(f"{minute} {hour} * * {','.join(map(str, row.get('triggerAtDay') or [row.get('weekday', 0)]))}")
            case "months":
                found.append(f"{minute} {hour} {row.get('triggerAtDayOfMonth') or row.get('dayOfMonth') or 1} * *")
            case _:
                found.append(f"{minute} {hour} * * *")
    return found


def _rows(given: dict[str, Any]) -> list[tuple[str, Any, str]]:
    if isinstance(rows := (given.get("assignments") or {}).get("assignments"), list):
        return [(str(row.get("name", "")), row.get("value"), row.get("type", "string")) for row in rows if row.get("name")]
    if isinstance(rows := (given.get("fields") or {}).get("values"), list):
        return [(str(row.get("name", "")), next((value for key, value in row.items() if key.endswith("Value")), ""), str(row.get("type", "stringValue")).removesuffix("Value")) for row in rows if row.get("name")]
    return [(str(row.get("name", "")), row.get("value"), kind) for kind, rows in (given.get("values") or {}).items() if isinstance(rows, list) for row in rows if row.get("name")]


def _assigned(node: dict[str, Any]) -> set[str]:
    return {name.partition(".")[0] for name, _, _ in _rows(node.get("parameters") or {})}


def _keeps(node: dict[str, Any]) -> bool:
    """True if a set node also gives the other fields of its input."""
    given, version = node.get("parameters") or {}, node.get("typeVersion", 1)
    if version >= 3.3:
        return bool(given.get("includeOtherFields"))
    return given.get("include", "all") != "none" if version >= 3 else not given.get("keepOnlySet")


def _fields(given: dict[str, Any]) -> dict[str, str]:
    """The names and the Python types of the answer of a model."""
    raw = given.get("jsonSchemaExample") or given.get("inputSchema") or given.get("jsonSchema")
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    names = {"string": "str", "number": "float", "integer": "int", "boolean": "bool", "array": "list[Any]", "object": "dict[str, Any]"}
    if isinstance(rows := data.get("properties"), dict):
        found = {key: names.get(str(row.get("type")) if isinstance(row, dict) else "", "Any") for key, row in rows.items()}
    else:
        found = {key: {bool: "bool", int: "int", float: "float", str: "str", list: "list[Any]", dict: "dict[str, Any]"}.get(type(value), "Any") for key, value in data.items()}
    return found if found and all(key.isidentifier() and not key.startswith("_") for key in found) else {}
