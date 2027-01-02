"""The tools of an importer: it makes steps, connections, and the record of each node. It never drops a node: one without a result stays in the report as open."""

import json
import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from fnmatch import fnmatchcase
from functools import partial
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from unop.plugins import PluginError, discover, load

from .apps import ACTIONS, BASES
from .graph import arrange, ran_before
from .ir import (EVENT, NOW, VARS, Connection, Edge, Either, Kind, Logic, Manual, Node, Ref, Scrubber, Step, Test, Text, Trigger, Unknown, Value, WorkflowIR, identifier, parts, text, unique, values,
                 walk)
from .ir import change as change_

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
SAFE = "/%:@!$&'()+,;=~-._"
MODELS = {"openai": ("openai", {}), "azure": ("openai", {}), "anthropic": ("anthropic", {}), "gemini": ("gemini", {}), "google": ("gemini", {}), "vertex": ("gemini", {}), "mistral": ("mistral", {}),
          "cohere": ("cohere", {}), "xai": ("xai", {}), "grok": ("xai", {}), "ollama": ("openai-compat", {"preset": "ollama"}), "groq": ("openai-compat", {"preset": "groq"}),
          "openrouter": ("openai-compat", {"preset": "openrouter"}), "deepseek": ("openai-compat", {"preset": "deepseek"})}


class Login(NamedTuple):
    """How a request gets its secret. header: a different header than Authorization."""

    ref: str = ""
    header: str = ""


class Draft:
    def __init__(self, name: str, source_format: str) -> None:
        self.scrub = Scrubber()
        self.flow = WorkflowIR(self.scrub.text(name, "the workflow", "name").strip() or "imported", source_format)
        self.used: set[str] = set()
        self.refs: dict[str, str] = {}  # a reference -> the login that it stands for
        self.names: dict[Any, str] = {}  # the ID of a node in the source -> the ID of its step
        self.presets = {name.removeprefix("pack:") for name in discover() if name.startswith("pack:")}

    # Nodes and steps

    def node(self, label: Any, type: Any, key: Any = None) -> Node:
        """Record one item of the source. key: other nodes can use its data with ref(), also before it is a step."""
        node = Node(self.scrub.text(str(label or type or "no name"), "a name", "label"), self.scrub.text(str(type or "?"), "a type", "type"))
        self.flow.nodes.append(node)
        if key is not None:
            node.step = self.names[key] = unique(identifier(node.label), self.used)
        return node

    def ref(self, key: Any, path: Sequence[str | int] = ()) -> Ref | Unknown:
        return Ref((self.names[key],), tuple(path)) if key in self.names else Unknown(f"{key}: {'.'.join(map(str, path))}")

    def step(self, node: Node, kind: Kind, **values: Any) -> Step:
        name, node.step = node.step or unique(identifier(node.label), self.used), ""
        step = Step(name, node.label, kind, node.type, **values)
        self.flow.steps.append(step)
        node.result, node.detail = "manual" if kind == "manual" else "step", f"step {step.id}"
        return step

    def manual(self, node: Node, why: str, source: Any = None, step: bool = True) -> Step | None:
        """A part that a person must write. The step stays in the flow, and a real run stops there."""
        shown = source if isinstance(source, str) or source is None else json.dumps(self.scrub.tree(_shown(source), node.label), indent=2, ensure_ascii=False, default=str)
        self.flow.manual_items.append(Manual(node.label, why, self.scrub.text(shown or "", node.label, "source")))
        made = self.step(node, "manual", note=why) if step else None
        node.result = "manual"
        node.detail = f"step {made.id}" if made else why
        return made

    def part(self, node: Node, detail: str) -> None:
        node.result, node.detail = "part", detail

    def note(self, node: Node, content: str) -> None:
        node.result, node.detail = "note", "a comment in the workflow"
        if content.strip():
            self.flow.notes.append(self.scrub.text(content.strip(), node.label, "note"))

    def trigger(self, node: Node, kind: str, detail: str = "", cron: str = "", timezone: str = "") -> Trigger:
        plugin = ""
        if kind == "webhook":
            plugin = '# [webhook]\n# enabled = true\n# secret_ref = "env://WEBHOOK_SECRET"'
        elif cron:
            plugin = f'# trigger = "cron"          # above the first [table]\n# [plugins.cron]\n# schedule = {json.dumps(self.scrub.text(cron, node.label))}' + (f"\n# timezone = {json.dumps(timezone)}" if timezone else "")
        trigger = Trigger(node.label, node.type, kind, self.scrub.text(detail, node.label, "detail"), plugin)
        self.flow.triggers.append(trigger)
        node.result, node.detail = "trigger", detail or kind
        return trigger

    def link(self, source: Step | None, target: Step | None, case: str | None = None) -> None:
        if source and target and all((edge.target, edge.case) != (target.id, case) for edge in source.next):
            source.next.append(Edge(target.id, case))

    def chain(self, steps: Sequence[Step | None]) -> None:
        for one, two in zip(steps, steps[1:]):
            if one and two:
                self.link(one, two)

    # Values

    def clean(self, value: Any, where: str, field: str = "") -> Any:
        """A value without its secrets. A removed secret is an Unknown: a request without it would be wrong."""
        if isinstance(value, str):
            found = self.scrub.text(value, where, field)
            return self._gaps(found, field)
        if isinstance(value, Mapping):
            return {str(self.scrub.text(str(key), where)): self.clean(item, where, str(key)) for key, item in value.items()}
        if isinstance(value, list):
            return [self.clean(item, where, field) for item in value]
        if isinstance(value, Text):
            return text(*(piece for item in value.parts for piece in parts(self.clean(item, where, field))))
        if isinstance(value, Either):
            return Either(tuple(self.clean(item, where, field) for item in value.parts))
        return Unknown(self.scrub.text(value.text, where, "expression")) if isinstance(value, Unknown) else value

    def _gaps(self, found: str, field: str) -> Value:
        if "[REMOVED]" not in found:
            return found
        pieces: list[Any] = []
        for number, part in enumerate(found.split("[REMOVED]")):
            pieces += [Unknown(f"the secret of {field or 'this text'}"), part] if number else [part]
        return text(*pieces)

    # Connections and requests

    def connect(self, base: str, login: Login = Login(), *, type: str = "http", name: str = "", headers: Mapping[str, str] | None = None, path: str = "") -> Connection:
        """The connection for this address and this login."""
        preset = self._preset(base, name, path) if type == "http" else None
        fixed = dict(headers or {})
        for row in self.flow.connections.values():
            if row.base_url == base and row.type == type and (row.secret_ref or "", row.secret_header or "") == login and row.headers == fixed:
                return row
        host = urlsplit(base).hostname or "server"
        wish = name or preset or re.sub(r"[^a-z0-9]+", "-", re.sub(r"^(?:www|api)\.|\.(?:com|org|net|io|dev|local|localhost|internal|co|app)$", "", host.lower())).strip("-") or "server"
        row = Connection(unique(wish, set(self.flow.connections), "-"), base, preset, type, login.ref or None, login.header or None, fixed)
        self.flow.connections[row.name] = row
        return row

    def _preset(self, base: str, name: str, path: str) -> str | None:
        """The pack of unop-connectors for this address, if it is installed. Several products of one company have the same address: the path or the name decides."""
        found = {}
        for preset in sorted(self.presets):
            with suppress(PluginError):
                for row in load(f"pack:{preset}")()["connections"].values():
                    pattern = re.sub(r"\\\{[^}]*\\\}", r"[A-Za-z0-9.-]+", re.escape(row["base_url"]))
                    if row.get("type", "http") == "http" and re.fullmatch(pattern, base):
                        found[preset] = [str(item) for item in row.get("paths", [])]
        if name in found or len(found) < 2:
            return name if name in found else next(iter(found), None)
        return next((preset for preset, paths in found.items() if any(fnmatchcase(path, item) for item in paths)), None)

    def secret(self, name: str, node: Node, field: str, raw: str = "", oauth: str = "", who: Any = None) -> str:
        """A reference instead of a secret. raw: the secret, if the file has it. who: what tells this login from a different one, if raw does not."""
        plain, login = f"oauth://{identifier(oauth).replace('_', '-')}" if oauth else f"env://{identifier(name, 'secret').upper()}", repr(who or raw)
        ref, number = plain, 2
        while self.refs.setdefault(ref, login) != login:
            ref, number = f"{plain}{'-' if oauth else '_'}{number}", number + 1
        self.scrub.secret(raw, node.label, field, ref) if raw else self.scrub.fields.setdefault((node.label, field), ref)
        return ref

    def login(self, node: Node, headers: dict[str, Value], host: str) -> tuple[Login, dict[str, str], dict[str, Value]]:
        """Take the secret out of the headers. Return the login, the fixed headers, and the headers that are not possible."""
        from .scrub import KEYS

        login, fixed, other = Login(), {}, {}
        secret = [name for name in headers if name.lower() in ("authorization", "proxy-authorization") or KEYS.search(name) and name.lower() not in ("content-type", "accept")]
        main = min(secret, key=lambda name: name.lower() != "authorization", default=None)
        base = identifier(host.removeprefix("api.").rpartition(".")[0] or host)
        for name, value in headers.items():
            low, raw = name.lower(), "".join(part for part in parts(value) if isinstance(part, str))
            if name == main and low in ("authorization", "proxy-authorization"):
                login = Login(self.secret(f"{base}_token", node, name, raw if isinstance(value, (str, Text)) else "", who=value))
            elif name == main:
                login = Login(self.secret(f"{base}_{name.removeprefix('X-').removeprefix('x-')}", node, name, raw, who=value), name)
            elif name in secret:
                self.scrub.secret(raw, node.label, name)
                self.lost(node, f"the header {name}")
            elif low in ("content-type", "accept", "content-length", "host", "connection", "accept-encoding", "user-agent"):
                continue
            elif isinstance(value, (str, int, float)) and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name) and self.scrub.text(str(value), node.label, name) == str(value):
                fixed[name] = str(value)
            else:
                other[name] = self.clean(value, node.label, name)
        return login, fixed, other

    def lost(self, node: Node, what: str) -> None:
        self.flow.manual_items.append(Manual(node.label, f"This request has more than one login, and a connection of unop has one. Dropped: {self.scrub.text(what, node.label)}"))

    def request(self, node: Node, method: Any, url: Value, *, headers: dict[str, Value] | None = None, query: dict[str, Value] | None = None, body: Value = None, form: dict[str, Value] | None = None,
                login: Login = Login()) -> Step | None:
        """An HTTP request. If the address is only known in the run, no policy can permit it: a person must write this step."""
        first = parts(url)[0] if parts(url) else ""
        method = str(method or "GET").upper() if isinstance(method, str) or not method else method
        match = re.match(r"(https?)://([^/?#\s]+)", first, re.I) if isinstance(first, str) else None
        if match is None or method not in METHODS or isinstance(first, str) and match.end() == len(first) and len(parts(url)) > 1:
            return self.manual(node, "The address or the method of this request is only known in the run. Write a connection with this address" if not isinstance(first, str) or match else
                               f"This is not a complete HTTP address: {self.scrub.text(first, node.label, 'url')[:100]}", {"method": str(method), "url": _shown(url)})
        assert isinstance(first, str)
        host = match[2]
        user, at, host = host.rpartition("@")
        if at:
            if login.ref:
                self.lost(node, "the credentials of this item, because its address has a login")
            login = Login(self.secret(f"{identifier(host)}_login", node, "url", user.partition(":")[2] or user, who=user))
        try:
            urlsplit(f"{match[1]}://{host}").port
        except ValueError:
            return self.manual(node, "The address of this request is not valid", {"method": method, "url": _shown(url)})
        base = f"{match[1].lower()}://{host.lower()}"
        found, fixed, other = self.login(node, headers or {}, host.partition(":")[0])
        if found.ref and login.ref:
            self.lost(node, "the credentials of this item, because its headers have a login")
        rest = (first[match.end():], *parts(url)[1:])
        path, asked = self._path(rest, node)
        if _refused(path):
            return self.manual(node, "unop refuses this path, because a server can read it as a different path", {"method": method, "url": _shown(url)})
        given: dict[str, Value] = {name: self.clean(value, node.label, name) for name, value in {**asked, **(query or {})}.items()}
        args: dict[str, Value] = {}
        if given:
            args["query"] = given
        if form:
            args["form"] = self.clean(form, node.label, "form")
        elif body not in (None, "", {}):
            args["json"] = self.clean(body, node.label, "body")
        for name, value in other.items():
            self.flow.manual_items.append(Manual(node.label, f"The header {name} changes in each run or has a secret. unop has only fixed headers in a connection", _shown(value)))
        return self.send(node, self.connect(base, found if found.ref else login, headers=fixed, path="".join(part if isinstance(part, str) else "x" for part in path.parts)), method, path, args)

    def _path(self, rest: Sequence[str | Ref | Unknown | Either], node: Node) -> tuple[Text, dict[str, Value]]:
        """The path, and the query as a table."""
        path: list[Any] = []
        query: list[Any] = []
        for part in rest:
            if query or isinstance(part, str) and "?" in part:
                if isinstance(part, str) and not query:
                    left, _, right = part.partition("?")
                    path.append(left)
                    query += ["", right]  # the first item says that the query started
                else:
                    query.append(part)
            else:
                path.append(part)
        clean: list[Any] = []
        for part in path:
            clean += [quote(item, safe=SAFE).replace("*", "%2A") if isinstance(item, str) else item for item in parts(self.clean(part.partition("#")[0] if isinstance(part, str) else part, node.label, "path"))]
        if not clean or not isinstance(clean[0], str) or not clean[0].startswith("/"):
            clean.insert(0, "/")
        table: dict[str, Value] = {}
        marks: list[Any] = []
        flat = ""
        for part in query:
            flat += part if isinstance(part, str) else f"\0{len(marks)}\0"
            marks += [] if isinstance(part, str) else [part]
        for name, value in parse_qsl(flat.partition("#")[0], keep_blank_values=True):
            table[re.sub("\0\\d+\0", "", name) or "value"] = text(*(marks[int(piece)] if number % 2 else piece for number, piece in enumerate(value.split("\0"))))
        return Text(tuple(clean)), table

    def send(self, node: Node, connection: Connection, method: str, path: Text, args: dict[str, Value], undo: str | None = None, irreversible: bool = False) -> Step:
        joined = text(*path.parts)
        path = Text(parts(joined))
        step = self.step(node, "request", connection=connection.name, method=method, path=path, args=args, undo=undo, irreversible=irreversible)
        self.permit(connection, method, "".join(part if isinstance(part, str) else "*" for part in path.parts))
        return step

    def permit(self, connection: Connection, method: str, path: str) -> None:
        if method not in connection.methods:
            connection.methods.append(method)
        path = unquote(path) if connection.type == "http" else path  # a policy compares the decoded path
        if path not in connection.paths:
            connection.paths.append(path)

    def action(self, node: Node, name: str, given: Mapping[str, Value], login: Login = Login(), base: str = "") -> Step | None:
        """A known operation of a product, such as slack.message."""
        action = ACTIONS[name]
        given = {key: value for key, value in given.items() if value not in (None, "")}
        if missing := [key for key in action.needs if key not in given]:
            return self.manual(node, f"The source has no value for {', '.join(missing)}", {key: _shown(value) for key, value in given.items()})
        cleaned = {key: self.clean(value, node.label, key) for key, value in given.items()}
        if action.connection == "mail":
            return self.mail(node, cleaned)

        def fill(item: Any) -> Any:
            if isinstance(item, str) and (match := re.fullmatch(r"\{(\w+)\}", item)):
                return cleaned.get(match[1], ...)
            if isinstance(item, dict):
                return {key: found for key, value in item.items() if (found := fill(value)) is not ...}
            return [found for value in item if (found := fill(value)) is not ...] if isinstance(item, list) else item

        pieces = [cleaned[match[1]] if (match := re.fullmatch(r"\{(\w+)\}", piece)) else piece for piece in re.split(r"(\{\w+\})", action.path)]
        path = Text(tuple(quote(item, safe="") if isinstance(item, str) and number % 2 else item for number, piece in enumerate(pieces) for item in parts(piece)))
        if _refused(path):
            return self.manual(node, "unop refuses a / or a similar sign in one part of a path", {key: _shown(value) for key, value in given.items()})
        connection = self.connect(base or BASES[action.connection], login if login.ref else Login(f"env://{action.connection.replace('-', '_').upper()}_TOKEN"), name=action.connection)
        args = {key: value for key, value in (("query", fill(action.query)), ("form" if action.form else "json", fill(action.body))) if value}
        undo = action.undo
        if undo and "{" in undo[1]:  # the undo needs the values of the path
            filled = [piece if not re.fullmatch(r"\{\w+\}", piece) else quote(value, safe="") if isinstance(value := cleaned.get(piece[1:-1]), str) else None for piece in re.split(r"(\{\w+\})", undo[1])]
            undo = (undo[0], "".join(map(str, filled)), undo[2]) if None not in filled else None  # quote: a value of the source is never code
        lines = None
        if undo:
            lines = f'await ctx.request("{connection.name}", "{undo[0]}", {_undo_path(undo[1])}{undo[2]})'
            self.permit(connection, undo[0], re.sub(r"<\w+>", "*", undo[1]))
        return self.send(node, connection, action.method, path, args, lines, action.irreversible)

    def mail(self, node: Node, given: Mapping[str, Any]) -> Step | None:
        to = given["to"][0] if isinstance(given["to"], list) and len(given["to"]) == 1 else given["to"]
        if isinstance(to, list) or isinstance(to, str) and re.search(r"[,;]", to):
            return self.manual(node, "One mail of unop has one recipient. Write one request for each address", {key: _shown(value) for key, value in given.items()})
        connection = self.connect("smtps://smtp.example.com", Login("env://SMTP_LOGIN"), type="smtp", name="mail")
        body = {"subject": given.get("subject") or node.label, "text": given.get("text") or ""}
        return self.send(node, connection, "SEND", Text(parts(to)), body, irreversible=True)

    def command(self, node: Node, script: str, resolve: Any = None, sign: tuple[str, str] = ("{{", "}}")) -> Step:
        """A command of a shell, over SSH. unop refuses all special characters there, thus a script goes into a file."""
        script = self.scrub.text(script.strip(), node.label, "command")
        connection = self.connect("ssh://ops@runner.example.com", type="ssh", name="runner")
        gaps = re.findall(re.escape(sign[0]) + r"(.*?)" + re.escape(sign[1]), script, re.S)
        for number, gap in enumerate(gaps, 1):
            name = f"INPUT_{number}"
            script = script.replace(f"{sign[0]}{gap}{sign[1]}", "${" + name + "}", 1)
            self.flow.manual_items.append(Manual(node.label, f"The script uses a value of the source. It is now the variable {name}: give it to the script on your server", gap.strip()))
        if "[REMOVED]" in script:
            self.flow.manual_items.append(Manual(node.label, "The script had a secret. Give it to the script on your server, for example as a variable"))
        plain = re.fullmatch(r"[A-Za-z0-9 _./:=@%+,-]+", script) and not re.search(r"(?:^|[/ ])\.{1,2}(?:[/ ]|$)|//", script)
        step = self.step(node, "command", connection=connection.name, method="EXEC", irreversible=True)
        if plain:
            step.path = Text((" ".join(script.split()),))
        else:
            step.path, step.fields = Text((f"sh unop-scripts/{step.id}.sh",)), script + "\n"
        self.permit(connection, "EXEC", str(step.path.parts[0]))
        return step

    def model(self, kind: str, model: Any) -> None:
        """The runner of the workflow. unop has one for each workflow."""
        name, settings = next((row for key, row in MODELS.items() if key in kind.lower()), ("openai-compat", {}))
        model = model if isinstance(model, str) and not model.startswith("=") else ""
        if self.flow.runner is None:
            self.flow.runner = (name, self.scrub.text(model, "the model", "model"), dict(settings))
        elif self.flow.runner[0] != name or model and self.flow.runner[1] and self.flow.runner[1] != model:
            why = f"The source also uses the model {self.scrub.text(model, 'the model', 'model') or '?'} of {kind}. A workflow has one runner: use model= in ctx.agent.run for a different model"
            if all(item.why != why for item in self.flow.manual_items):
                self.flow.manual_items.append(Manual("The model", why))

    # The end

    def finish(self) -> WorkflowIR:
        """Put the steps into an order, check that each reference has a step that ran before, and write each open expression into the report."""
        flow = self.flow
        for step in flow.steps:
            if step.kind == "choose" and (not step.cases or step.cases[-1][1] is not True):
                step.cases.append((unique("none", {name for name, _ in step.cases}), True))
        for step in flow.steps:
            for item in (item for part in values(step) for item in walk(part) if isinstance(item, Ref) and VARS in item.sources):
                flow.vars.setdefault(str(item.path[0]), "example")
        flow.layout = layout = arrange(flow)
        table = {step.id: step for step in flow.steps}
        place = {name: number for number, name in enumerate((EVENT, *table))}

        def known(item: Any, step: Step) -> Any:
            if isinstance(item, Unknown):
                return Unknown(self.scrub.text(item.text, "an expression", "expression"))
            if item.sources[0] in (VARS, NOW):
                return item
            sources = tuple(sorted((name for name in dict.fromkeys(item.sources) if name in place), key=place.__getitem__))
            shown = str(_shown(item))
            if not sources or any(name != EVENT and not _gives(table[name], item.path) for name in sources):
                return Unknown(f"{shown}: this step does not have this value")
            if EVENT not in sources and not ran_before(layout, step.id, sources):
                return Unknown(f"{shown}: this step does not always run before")
            return Ref(sources, item.path, item.as_json)

        def closed(item: Any) -> Any:
            """A choice between values with an open part is open: nobody knows if the run needs this part."""
            if isinstance(item, Either) and any(isinstance(part, Unknown) for part in walk(item)):
                return Unknown(" || ".join(str(_shown(part)) for part in item.parts))
            if isinstance(item, dict):
                return {key: closed(value) for key, value in item.items()}
            if isinstance(item, list):
                return [closed(value) for value in item]
            if isinstance(item, (Text, Logic)):
                return type(item)(**{**item.__dict__, "parts": tuple(map(closed, item.parts))})
            return Test(item.op, closed(item.left), closed(item.right)) if isinstance(item, Test) else item

        def change(value: Any, new: Any) -> Any:
            return closed(change_(value, new))

        for step in flow.steps:
            new = partial(known, step=step)
            step.path = change(step.path, new)
            step.args = {key: change(value, new) for key, value in step.args.items()}
            step.fields, step.prompt = change(step.fields, new), change(step.prompt, new)
            step.cases = [(name, change(condition, new)) for name, condition in step.cases]
        for step in flow.steps:  # a condition with a pattern that Python cannot read
            step.cases = [(name, _patterns(condition)) for name, condition in step.cases]
            open_ = dict.fromkeys(item.text for part in values(step) for item in walk(part) if isinstance(item, Unknown))
            for expression in open_:
                flow.manual_items.append(Manual(step.label, "unop-import did not convert an expression. A real run stops in this step", expression))
            for node in flow.nodes:
                if open_ and node.detail == f"step {step.id}" and node.result == "step":
                    node.result = "manual"
        return flow


def _gives(step: Step, path: Sequence[str | int]) -> bool:
    """False if the output of this step cannot have this value."""
    if step.kind in ("choose", "approve"):
        return tuple(path) == ("case",)
    if step.kind == "join":
        return False
    if step.kind == "command":
        return tuple(path) in (("stdout",), ("stderr",), ("exit_code",))
    if step.kind == "set":
        found: Any = step.fields
        for key in path:
            if isinstance(found, (Ref, Unknown)):
                return True
            if isinstance(found, dict) and key in found or isinstance(found, list) and isinstance(key, int) and key < len(found):
                found = found[key]  # type: ignore[index]
            else:
                return False
    return True


def _patterns(condition: Any) -> Any:
    if isinstance(condition, Logic):
        return Logic(condition.op, tuple(map(_patterns, condition.parts)))
    if isinstance(condition, Test) and condition.op == "matches":
        try:
            re.compile(str(condition.right))
        except re.error:
            return Unknown(f"{_shown(condition.left)} matches {_shown(condition.right)}")
    return condition


def _refused(path: Text) -> bool:
    """The paths that the policy of unop never permits."""
    raw = "".join(part if isinstance(part, str) else "x" for part in path.parts)
    plain = unquote(raw)
    return bool(re.search(r"%2f|%5c", raw, re.I) or re.search(r"%2[ef5]|\\|[\x00-\x1f\x7f]", plain, re.I)) or any(part.partition(";")[0] in (".", "..") for part in plain.split("/"))


def _undo_path(path: str) -> str:
    """<name> is a value of the answer."""
    if "<" not in path:
        return json.dumps(path)
    return 'f"' + re.sub(r"<(\w+)>", r"{data['\1']}", path) + '"'


def _shown(value: Any) -> Any:
    """A value for a person."""
    if isinstance(value, Ref):
        return "<" + ".".join(map(str, (value.sources[0].lstrip("@"), *value.path))) + ">"
    if isinstance(value, Unknown):
        return value.text
    if isinstance(value, Either):
        return " || ".join(str(_shown(part)) for part in value.parts)
    if isinstance(value, Text):
        return "".join(str(_shown(part)) for part in value.parts)
    if isinstance(value, dict):
        return {key: _shown(item) for key, item in value.items()}
    return [_shown(item) for item in value] if isinstance(value, list) else value

