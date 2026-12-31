"""Postman: a collection of version 2.0 or 2.1. Its requests become steps, one after the other."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft, Login
from ..expressions import json_value, template
from ..ir import VARS, Manual, Node, Ref, Step, Unknown, Value

SETS = re.compile(r"""pm\.(?:environment|collectionVariables|globals|variables)\.set\(\s*["'](\w+)["']\s*,\s*(?:pm\.response\.json\(\)|[A-Za-z_]\w*)((?:\.\w+|\[\d+\])+)\s*\)""")


def detect(data: Any) -> bool:
    return isinstance(data.get("item"), list) and "info" in data or isinstance(data.get("collection"), dict) and "item" in data["collection"]


def split(data: Any) -> Iterable[tuple[str, Any]]:
    data = data.get("collection") or data
    return [(str(data["info"].get("name") or ""), data)]


def read(data: Any, draft: Draft) -> None:
    _Collection(draft, data).read()


class _Collection:
    def __init__(self, draft: Draft, data: Any) -> None:
        self.draft, self.data = draft, data
        self.variables: dict[str, str] = {}
        self.answers: dict[str, Ref] = {}
        for row in data.get("variable") or []:
            name, raw = str(row.get("key") or row.get("id") or ""), str(row.get("value") or "")
            kept = draft.scrub.text(raw, "the variables", name)
            if name and raw and kept == raw:
                self.variables[name] = raw

    def read(self) -> None:
        trigger = self.draft.trigger(self.draft.node("collection", "collection"), "manual", "a person starts it")
        self.scripts(self.data, "The collection")
        steps = self.folder(self.data["item"], self.data.get("auth"))
        self.draft.chain(steps)
        trigger.first = [step.id for step in steps[:1] if step]

    def folder(self, rows: list[dict[str, Any]], auth: Any) -> list[Step | None]:
        steps: list[Step | None] = []
        for row in rows:
            name = row.get("name") or "request"
            if "item" in row:
                node = self.draft.node(name, "folder")
                self.draft.part(node, f"a folder with {len(row['item'])} items")
                self.scripts(row, node.label)
                steps += self.folder(row["item"], row.get("auth") or auth)
                continue
            node = self.draft.node(name, "request")
            step = self.request(node, row.get("request") or {}, auth)
            steps.append(step)
            for script in self.scripts(row, node.label):
                for variable, path in SETS.findall(script):
                    if step:
                        self.answers[variable] = Ref((step.id,), tuple(int(item) if item.isdigit() else item for item in re.findall(r"\w+", path)))
        return steps

    def scripts(self, row: dict[str, Any], label: str) -> list[str]:
        found = []
        for event in row.get("event") or []:
            lines = (event.get("script") or {}).get("exec") or []
            script = "\n".join(lines) if isinstance(lines, list) else str(lines)
            if script.strip():
                found.append(script)
                rest = SETS.sub("", script)
                why = "A script before the request" if event.get("listen") == "prerequest" else "The tests of the answer"
                if re.sub(r"(?m)^\s*(?:(?:const|let|var)\s+\w+\s*=\s*pm\.response\.json\(\)|[;\s]*)\s*;?\s*$", "", rest).strip():
                    self.draft.flow.manual_items.append(Manual(label, f"{why}. unop-import never converts or starts code", self.draft.scrub.text(script, label, "script")))
        return found

    def resolve(self, name: str) -> Value:
        if name in self.answers:
            return self.answers[name]
        if name in self.variables:
            return self.value(self.variables[name]) if "{{" in self.variables[name] and name not in self.variables[name] else self.variables[name]
        if re.fullmatch(r"\w+", name) and self.draft.scrub.text("Xx1", "", name) == "Xx1" and not re.search(r"(?i)token|key|secret|password|url|host", name):
            self.draft.flow.vars.setdefault(name, "example")
            return Ref((VARS,), (name,))
        return Unknown(name)

    def value(self, raw: Any) -> Value:
        return template(raw, self.resolve) if isinstance(raw, str) else raw

    def request(self, node: Node, given: Any, auth: Any) -> Step | None:
        if isinstance(given, str):
            given = {"url": given}
        url = given.get("url") or ""
        raw = url if isinstance(url, str) else url.get("raw") or ""
        if isinstance(url, dict):
            off = [row for row in url.get("query") or [] if row.get("disabled")]
            for row in off:
                raw = re.sub(rf"[?&]{re.escape(str(row.get('key')))}={re.escape(str(row.get('value') or ''))}", "", raw)
            for row in url.get("variable") or []:
                raw = raw.replace(f"/:{row.get('key')}", f"/{row.get('value') or ''}")
        raw = raw if "://" in raw or raw.startswith("{{") else f"https://{raw}"
        headers = {str(row.get("key")): self.value(str(row.get("value") or "")) for row in given.get("header") or [] if isinstance(row, dict) and row.get("key") and not row.get("disabled")}
        body, form = self.body(given.get("body") or {}, node)
        return self.draft.request(node, given.get("method") or "GET", self.value(raw), headers=headers, body=body, form=form, login=self.login(node, given.get("auth") or auth))

    def body(self, given: dict[str, Any], node: Node) -> tuple[Value, dict[str, Value] | None]:
        mode = given.get("mode")
        if mode == "raw" and str(given.get("raw") or "").strip():
            raw = re.sub(r"(?m)^\s*//.*$", "", str(given["raw"]))
            return json_value(self.value(raw), raw), None
        if mode == "urlencoded":
            return None, {str(row.get("key")): self.value(str(row.get("value") or "")) for row in given.get("urlencoded") or [] if not row.get("disabled")}
        if mode == "graphql":
            inner = given.get("graphql") or {}
            rows = str(inner.get("variables") or "{}")
            return {"query": self.value(str(inner.get("query") or "")), "variables": json_value(self.value(rows), rows)}, None
        return (Unknown(f"a body of the type {mode}"), None) if mode and given.get(mode) else (None, None)

    def login(self, node: Node, auth: Any) -> Login:
        if not isinstance(auth, dict) or auth.get("type") in (None, "noauth"):
            return Login()
        kind = str(auth["type"])
        rows = auth.get(kind) or {}
        rows = {str(row.get("key")): row.get("value") for row in rows} if isinstance(rows, list) else rows
        if kind == "oauth2":
            return Login(self.draft.secret("", node, "auth oauth2", str(rows.get("accessToken") or ""), oauth=str(rows.get("tokenName") or "account"), who=rows))
        if kind == "apikey":
            if rows.get("in") == "query":
                self.draft.flow.manual_items.append(Manual(node.label, "This login puts its secret into the address. unop has only a login in a header"))
                self.draft.scrub.secret(str(rows.get("value") or ""), node.label, "auth apikey")
                return Login()
            return Login(self.draft.secret("api_key", node, "auth apikey", str(rows.get("value") or "")), str(rows.get("key") or "X-Api-Key"))
        if kind == "basic":
            self.draft.flow.manual_items.append(Manual(node.label, 'The secret must be the complete value "Basic <base64 of USER:PASSWORD>"'))
            return Login(self.draft.secret("basic_login", node, "auth basic", str(rows.get("password") or ""), who=rows))
        if kind == "bearer":
            return Login(self.draft.secret("api_token", node, "auth bearer", str(rows.get("token") or "")))
        self.draft.flow.manual_items.append(Manual(node.label, f"unop has no login of the type {kind}"))
        return Login()


