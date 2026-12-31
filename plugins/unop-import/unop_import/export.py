"""Write a unop workflow in a different format. A step without an equal becomes a part that stops the run there, and it is in the list of open parts. No secret goes out: the file has only the names of the connections."""

import json
import re
import uuid
from pathlib import Path
from typing import Any

from .bundle import pack
from .graph import _after, _reach
from .ir import EVENT, NOW, Condition, Edge, Either, ImportProblem, Logic, Ref, Step, Test, Text, Unknown, Value, WorkflowIR, parts, unique, values, walk
from .reader import read

FORMATS = {"bundle": (".zip", "one file with the complete workflow and its digests"), "asl": (".json", "AWS Step Functions"), "n8n": (".json", "n8n"), "github-actions": (".yml", "GitHub Actions")}


def export(workflow: Path, to: str, out: Path) -> list[str]:
    """Write the file. Return the parts that a person must complete."""
    if to not in FORMATS:
        raise ImportProblem(f"unop-import cannot write {to}. It writes {', '.join(FORMATS)}")
    if out.exists():
        raise ImportProblem(f"{out} exists. Select a different --out")
    out.parent.mkdir(parents=True, exist_ok=True)
    if to == "bundle":
        pack(workflow, out)
        return []
    flow = read(workflow)
    writer = {"asl": _Asl, "n8n": _N8n, "github-actions": _Actions}[to](flow)
    content = writer.write()
    with out.open("x", encoding="utf-8", newline="\n") as file:
        file.write(content)
    return writer.open


class _Writer:
    several = False  # True: the format can select the last of several steps that ran
    texts = True  # contains() looks only into a text

    def __init__(self, flow: WorkflowIR) -> None:
        self.flow, self.open = flow, list(flow.notes)
        self.table = {step.id: step for step in flow.steps}
        targets = {edge.target for step in flow.steps for edge in step.next}
        self.starts = [step.id for step in flow.steps if step.id not in targets]
        for step in list(flow.steps):
            gaps = [item for part in values(step) if step.kind != "manual" for item in walk(part) if isinstance(item, Unknown) or isinstance(item, Ref) and len(item.sources) > 1 and not self.several]
            if step.kind != "manual" and (gaps or not self.can(step)):
                shown = gaps[0].text if gaps and isinstance(gaps[0], Unknown) else f"a value of the last of several steps: {', '.join(getattr(gaps[0], 'sources', ()))}" if gaps else f"a step of the type {step.kind}"
                self.demote(step, shown)
            if any(isinstance(item, Test) and item.op == "contains" for _, case in step.cases for item in walk(case)) and self.texts:
                self.open.append(f"{step.id}: here, 'contains' looks only into a text. Change it if the value is a list")
            if step.kind == "manual":
                self.open.append(f"{step.id}: {step.note}")

    def demote(self, step: Step, why: str) -> None:
        """A step that this format cannot show. If it selected the next step, a new step after it reads its answer {"case": NAME}."""
        if step.cases:
            name = unique(f"{step.id}_select", set(self.table))
            select = Step(name, name, "choose", step.type, step.next, cases=[(case, Test("==", Ref((step.id,), ("case",)), case) if case != step.cases[-1][0] else True) for case, _ in step.cases])
            self.flow.steps.insert(self.flow.steps.index(step) + 1, select)
            self.table[name], step.next = select, [Edge(name)]
            why += f'. It must give {{"case": NAME}} with one of {", ".join(case for case, _ in step.cases)}'
        step.prompt, step.note, step.kind, step.cases = _plain(step.prompt) or f"{step.method} {_plain(step.path)}".strip(), why, "manual", []

    def can(self, step: Step) -> bool:
        return True

    def write(self) -> str:
        raise NotImplementedError

    def url(self, step: Step) -> Text:
        return Text(parts(_join(self.flow.connections[step.connection].base_url, step.path)))

    def secrets(self) -> list[str]:
        """What a person must set, for a comment in the new file."""
        used = {step.connection for step in self.flow.steps if step.kind == "request"}
        return [f"{row.name}: the header {row.secret_header or 'Authorization'} for {row.base_url}. In unop it was {row.secret_ref}" for row in self.flow.connections.values() if row.name in used and row.secret_ref]


def _join(base: str, path: Text) -> Value:
    from .ir import text

    return text(base, *path.parts)


def _plain(value: Value) -> str:
    return "".join(part if isinstance(part, str) else "..." for part in parts(value))


# AWS Step Functions

class _Asl(_Writer):
    """The data of the workflow is one JSON object: the event, and steps.NAME for the output of each step."""

    def can(self, step: Step) -> bool:
        lists = [item for part in values(step) for item in walk(part) if isinstance(item, list) and any(isinstance(row, (Ref, Text)) for row in item)]
        if any(isinstance(item, Either) for part in values(step) for item in walk(part)):
            return False
        return step.kind in ("request", "set", "choose", "approve", "join") and not lists and not any(isinstance(item, Ref) and item.as_json for part in values(step) for item in walk(part)) and \
            all(isinstance(item.left, Ref) or item.op in ("==", "!=") and not isinstance(item.left, Text) for part in values(step) for item in walk(part) if isinstance(item, Test))

    def write(self) -> str:
        self.after = _after(self.flow.steps)
        self.place = {step.id: number for number, step in enumerate(self.flow.steps)} | {"end": len(self.flow.steps)}
        self.where: dict[str, str] = {EVENT: "$"}  # a step -> the place of its output
        states: dict[str, Any] = {}
        self.todo: set[str] = set()
        self.names = set(self.table)
        notes = "; ".join(self.secrets())
        first = self.starts[0]
        if len(self.starts) > 1:
            first = self.many(self.starts, "end", states, "start", "$")
            for name in sorted(self.todo):
                self.region(name, "end", states, "$")
        else:
            self.region(first, "end", states, "$")
        return json.dumps({"Comment": f"{self.flow.name}, from unop." + (f" Make these connections in Amazon EventBridge, and set their ARN: {notes}" if notes else ""), "StartAt": first, "States": states}, indent=2, ensure_ascii=False) + "\n"

    def region(self, start: str, stop: str, states: dict[str, Any], root: str) -> str:
        """All states from start to the step before stop. The steps of a parallel branch go into their own region."""
        outer, self.todo = self.todo, {start}
        while self.todo:
            name = min(self.todo, key=self.place.__getitem__)  # the steps before a join come before it, thus the place of their data is known
            self.todo.discard(name)
            if name not in states and name not in (stop, "end"):
                self.state(self.table[name], stop, states, root)
        self.todo = outer
        return start

    def many(self, targets: list[str], stop: str, states: dict[str, Any], name: str, root: str) -> str:
        """A Parallel state for several next steps. Return its name."""
        join = min(set.intersection(*(self.after[target] for target in targets)), key=self.place.__getitem__)
        members = [_reach(target, join, self.table) for target in targets if target != join]
        if sum(map(len, members)) > len(set().union(*members)):
            raise ImportProblem("the parallel branches of this workflow share a step. Step Functions cannot show this")
        label = f"{name}_parallel"
        branches = []
        for number, target in enumerate(target for target in targets if target != join):
            inner: dict[str, Any] = {}
            branches.append({"StartAt": self.region(target, join, inner, f"$.parallel.{label}[{number}]"), "States": inner})
        self.todo.add(join)
        states[label] = {"Type": "Parallel", "Branches": branches, "ResultPath": f"$.parallel.{label}", **self.next(join, stop)}
        # After the join, the data of a branch is in the list of the Parallel state. In the branch itself, it is at its usual place
        for number, member in enumerate(members):
            for step in member:
                self.where[step] = f"{'$' if root == '$' else root}.parallel.{label}[{number}].steps.{step}"
        return label

    def next(self, target: str, stop: str) -> dict[str, Any]:
        return {"End": True} if target in (stop, "end") else {"Next": target}

    def follow(self, step: Step, case: str | None, stop: str, states: dict[str, Any], root: str) -> str:
        targets = list(dict.fromkeys(edge.target for edge in step.next if edge.case == case))
        if len(targets) > 1:
            return self.many(targets, stop, states, step.id + (f"_{case}" if case else ""), root)
        self.todo |= set(targets)
        return targets[0] if targets else "end"

    def done(self, states: dict[str, Any]) -> str:
        """A last state for a choice that selects nothing. Each region has its own, because a name is there only one time."""
        name = next((name for name, state in states.items() if state.get("Type") == "Succeed"), "") or unique("done", self.names)
        states[name] = {"Type": "Succeed"}
        return name

    def state(self, step: Step, stop: str, states: dict[str, Any], root: str) -> None:
        states[step.id] = {}  # keeps the order of the steps
        state = self.body(step)
        self.where[step.id] = f"$.steps.{step.id}"
        if step.kind == "choose":
            rows = []
            for case, condition in step.cases:
                target = self.follow(step, case, stop, states, root)
                if target in (stop, "end"):
                    target = self.done(states)
                if condition is True:
                    state["Default"] = target
                    break
                rows.append(self.condition(condition) | {"Next": target})
            state["Choices"] = rows
        elif step.kind == "approve":
            state |= self.next(self.follow(step, "granted", stop, states, root), stop)
            target = self.follow(step, "denied", stop, states, root)
            if target in (stop, "end"):
                target = self.done(states)
            state["Catch"] = [{"ErrorEquals": ["Denied"], "ResultPath": None, "Next": target}]
            self.open.append(f"{step.id}: a person answers with SendTaskSuccess, or with SendTaskFailure and the error Denied. Set the ARN of the topic")
        else:
            state |= self.next(self.follow(step, None, stop, states, root), stop)
        states[step.id] = state

    def body(self, step: Step) -> dict[str, Any]:
        out = {"ResultPath": f"$.steps.{step.id}"}
        match step.kind:
            case "request":
                row = self.flow.connections[step.connection]
                given: dict[str, Any] = {"Method": step.method, **self.field("ApiEndpoint", self.url(step))}
                if row.secret_ref:
                    given["Authentication"] = {"ConnectionArn": f"arn:aws:events:us-east-1:000000000000:connection/{row.name}/ID"}
                headers = dict(row.headers) | ({"Content-Type": "application/x-www-form-urlencoded"} if "form" in step.args else {})
                given |= {"Headers": headers} if headers else {}
                for word, name in (("query", "QueryParameters"), ("json", "RequestBody"), ("form", "RequestBody")):
                    if word in step.args:
                        given |= self.field(name, step.args[word])
                if "form" in step.args:
                    given["Transform"] = {"RequestBodyEncoding": "URL_ENCODED"}
                return {"Type": "Task", "Resource": "arn:aws:states:::http:invoke", "Parameters": given, **out}
            case "set":
                return {"Type": "Pass", "Parameters": self.tree(step.fields), **out} if isinstance(step.fields, dict) else {"Type": "Pass", "Result": step.fields, **out}
            case "choose":
                return {"Type": "Choice"}
            case "join":
                return {"Type": "Pass"}
            case "approve":
                return {"Type": "Task", "Resource": "arn:aws:states:::sns:publish.waitForTaskToken", "Comment": "An approval of a person",
                        "Parameters": {"TopicArn": "arn:aws:sns:us-east-1:000000000000:approval", "Message": {**self.field("question", step.prompt), "token.$": "$$.Task.Token"}}, **out}
        return {"Type": "Task", "Resource": "arn:aws:lambda:us-east-1:000000000000:function:WRITE_THIS_STEP", "Comment": f"Write this step: {step.note}"[:1000], **out}

    def field(self, name: str, value: Value) -> dict[str, Any]:
        if isinstance(value, (Ref, Text)) and any(not isinstance(part, str) for part in parts(value)):
            return {f"{name}.$": self.value(value)}
        return {name: self.tree(value) if isinstance(value, (dict, list)) else _plain(value) if isinstance(value, Text) else value}

    def tree(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {name: item for key, row in value.items() for name, item in self.field(key, row).items()}
        return [self.tree(item) for item in value] if isinstance(value, list) else value

    def value(self, value: Value) -> str:
        if value == Ref((NOW,)):
            return "$$.State.EnteredTime"
        if isinstance(value, Ref):
            source = value.sources[0]
            step = self.table.get(source)
            path = ("ResponseBody", *value.path) if step and step.kind == "request" else value.path
            return self.where.get(source, f"$.steps.{source}") + "".join(f"[{key}]" if isinstance(key, int) else f".{key}" if re.fullmatch(r"[A-Za-z_]\w*", key) else f"['{key}']" for key in path)
        shape = "".join(re.sub(r"([\\'{}])", r"\\\1", part) if isinstance(part, str) else "{}" for part in parts(value))
        return f"States.Format('{shape}', {', '.join(self.value(part) for part in parts(value) if not isinstance(part, str))})"

    def condition(self, item: Condition) -> dict[str, Any]:
        if isinstance(item, Logic):
            rows = [self.condition(part) for part in item.parts]
            return {"Not": rows[0]} if item.op == "not" else {"And" if item.op == "and" else "Or": rows}
        assert isinstance(item, Test)
        if isinstance(item.right, Ref) and not isinstance(item.left, Ref) and item.op in ("==", "!="):
            item = Test(item.op, item.right, item.left)
        if not isinstance(item.left, Ref):  # two fixed values, because [vars] has one of them
            return {"Variable": "$", "IsPresent": (item.left == item.right) is (item.op == "==")}
        left, right = self.value(item.left), item.right
        kind = "Boolean" if isinstance(right, bool) else "Numeric" if isinstance(right, (int, float)) else "String"
        there = {"Variable": left, "IsPresent": True}
        match item.op:
            case "exists":
                return {"And": [there, {"Not": {"Variable": left, "IsNull": True}}]}
            case "empty":
                return {"Or": [{"Not": there}, {"Variable": left, "IsNull": True}, {"Variable": left, "StringEquals": ""}]}
            case "true":
                return {"Or": [{"Variable": left, "BooleanEquals": True}, {"Variable": left, "StringEquals": "true"}]}
            case "contains" | "starts" | "ends":
                inner = re.sub(r"([\\*])", r"\\\1", str(right))
                return {"Variable": left, "StringMatches": {"contains": f"*{inner}*", "starts": f"{inner}*", "ends": f"*{inner}"}[item.op]}
            case "!=":
                return {"Not": self.condition(Test("==", item.left, right))}
        word = {"==": "Equals", ">": "GreaterThan", "<": "LessThan", ">=": "GreaterThanEquals", "<=": "LessThanEquals"}.get(item.op, "Equals")
        return {"Variable": left, f"{kind}{word}Path": self.value(right)} if isinstance(right, Ref) else {"Variable": left, f"{kind}{word}": right}


# n8n

class _N8n(_Writer):
    several = True

    def can(self, step: Step) -> bool:
        return step.kind != "approve"

    def write(self) -> str:
        event = any(isinstance(item, Ref) and EVENT in item.sources for step in self.flow.steps for part in values(step) for item in walk(part))
        self.nodes: list[dict[str, Any]] = []
        self.links: dict[str, list[list[dict[str, Any]]]] = {}
        level: dict[str, int] = {}
        for step in self.flow.steps:
            level.setdefault(step.id, 1)
            for edge in step.next:
                level[edge.target] = max(level.get(edge.target, 1), level[step.id] + 1)
        # without webhookId, n8n puts its own ID and the name of the node before the path
        self.add("Webhook", "webhook", 2, {"httpMethod": "POST", "path": self.flow.name}, (0, 0),
                 {"webhookId": str(uuid.uuid5(uuid.NAMESPACE_URL, self.flow.name))}) if event else self.add("Start", "manualTrigger", 1, {}, (0, 0))
        rows: dict[int, int] = {}
        for step in self.flow.steps:
            column = level[step.id]
            rows[column] = rows.get(column, -1) + 1
            self.node(step, (column * 260, rows[column] * 180))
        merges = self.merges()
        trigger = self.nodes[0]["name"]
        for name in self.starts:
            self.link(trigger, 0, name, merges)
        for step in self.flow.steps:
            cases = [case for case, _ in step.cases]
            for edge in step.next:
                self.link(step.id, cases.index(edge.case) if edge.case in cases else 0, edge.target, merges)
        for name, sources in merges.items():
            if sources:
                target = self.table[name]
                at = next(node for node in self.nodes if node["name"] == name)["position"]
                self.add(f"{name}: wait", "merge", 3, {"numberInputs": max(sources.values()) + 1}, (at[0] - 130, at[1]))
                self.links[f"{name}: wait"] = [[{"node": target.id, "type": "main", "index": 0}]]
        if notes := self.secrets():
            self.add("Credentials", "stickyNote", 1, {"content": "Make a Header Auth credential for each of these:\n\n" + "\n".join(f"- {note}" for note in notes), "width": 420, "height": 80 + 40 * len(notes)}, (0, -260))
        return json.dumps({"name": self.flow.name, "active": False, "nodes": self.nodes, "connections": {name: {"main": outputs} for name, outputs in self.links.items()}, "settings": {"executionOrder": "v1"}}, indent=2, ensure_ascii=False) + "\n"

    def merges(self) -> dict[str, dict[str, int]]:
        """A step after parallel branches -> the steps before it, each with the number of its branch. n8n starts it several times without a Merge node."""
        after, place = _after(self.flow.steps), {step.id: number for number, step in enumerate(self.flow.steps)} | {"end": len(self.flow.steps)}
        found: dict[str, dict[str, int]] = {}
        groups = [self.starts] + [[edge.target for edge in step.next if edge.case == case] for step in self.flow.steps for case in dict.fromkeys(edge.case for edge in step.next)]
        for targets in groups:
            if len(targets) < 2 or (join := min(set.intersection(*(after[name] for name in targets)), key=place.__getitem__)) == "end":
                continue
            rows = found.setdefault(join, {})
            for target in targets:
                if target != join:
                    number = max(rows.values(), default=-1) + 1
                    rows |= {name: number for name in _reach(target, join, self.table)}
        return found

    def link(self, source: str, output: int, target: str, merges: dict[str, dict[str, int]]) -> None:
        rows = self.links.setdefault(source, [])
        rows += [[] for _ in range(output + 1 - len(rows))]
        inputs = merges.get(target, {})
        rows[output].append({"node": f"{target}: wait" if inputs else target, "type": "main", "index": inputs.get(source, 0)})

    def add(self, name: str, kind: str, version: float, given: dict[str, Any], at: tuple[int, int], more: dict[str, Any] | None = None) -> None:
        kind = kind if "." in kind else f"n8n-nodes-base.{kind}"
        self.nodes.append({"id": f"unop-{len(self.nodes)}", "name": name, "type": kind, "typeVersion": version, "position": list(at), "parameters": given,
                           **({} if kind.endswith((".webhook", ".manualTrigger", ".merge", ".stickyNote")) else {"executeOnce": True}), **(more or {})})  # a step of unop runs one time, also after a Merge node

    def node(self, step: Step, at: tuple[int, int]) -> None:
        match step.kind:
            case "request":
                row = self.flow.connections[step.connection]
                given: dict[str, Any] = {"method": step.method, "url": self.text(self.url(step), True)}
                more = None
                if row.secret_ref:
                    given |= {"authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth"}
                    more = {"credentials": {"httpHeaderAuth": {"id": "", "name": row.name}}}
                if row.headers:
                    given |= {"sendHeaders": True, "headerParameters": {"parameters": [{"name": name, "value": value} for name, value in row.headers.items()]}}
                if "query" in step.args:
                    given |= {"sendQuery": True, "specifyQuery": "json", "jsonQuery": self.tree(step.args["query"])}
                if "json" in step.args:
                    given |= {"sendBody": True, "specifyBody": "json", "jsonBody": self.tree(step.args["json"])}
                if isinstance(form := step.args.get("form"), dict):
                    given |= {"sendBody": True, "contentType": "form-urlencoded", "bodyParameters": {"parameters": [{"name": name, "value": self.text(value)} for name, value in form.items()]}}
                self.add(step.id, "httpRequest", 4.2, given, at, more)
            case "set":
                self.add(step.id, "set", 3.4, {"mode": "raw", "jsonOutput": self.tree(step.fields if isinstance(step.fields, dict) else {"value": step.fields})}, at)
            case "choose":
                rules = [{"conditions": self.rule(condition), "renameOutput": True, "outputKey": case} for case, condition in step.cases if condition is not True]
                self.add(step.id, "switch", 3.2, {"rules": {"values": rules}, "options": {"fallbackOutput": "extra"}}, at)
            case "command":
                self.add(step.id, "ssh", 1, {"command": str(step.fields)}, at)
                self.open.append(f"{step.id}: set the SSH credential of n8n")
            case "agent":
                self.add(step.id, "@n8n/n8n-nodes-langchain.agent", 1.7, {"promptType": "define", "text": self.text(step.prompt)}, at)
                self.open.append(f"{step.id}: connect a chat model to this node" + (f", and an output parser with the fields {', '.join(step.answer)}" if step.answer else ""))
            case "join":
                self.add(step.id, "noOp", 1, {}, at)
            case _:
                self.add(step.id, "code", 2, {"jsCode": f"// {step.note}\n" + "".join(f"// {line}\n" for line in _plain(step.prompt).splitlines()) + f"throw new Error({json.dumps(f'Write this step: {step.id}')});"}, at)

    def js(self, value: Value) -> str:
        """A value as JavaScript for one {{ }}."""
        if value == Ref((NOW,)):
            return "$now.toISO()"
        if isinstance(value, Either):
            return f"({' || '.join(map(self.js, value.parts))})"
        if isinstance(value, Ref):
            found = ""
            for source in value.sources:  # the last one that ran
                step = self.table.get(source)
                path = ("body", *value.path) if source == EVENT else ("value", *value.path) if step and step.kind == "set" and not isinstance(step.fields, dict) else \
                    ("code",) if step and step.kind == "command" and value.path == ("exit_code",) else value.path
                name = "Webhook" if source == EVENT else source
                item = "first()"
                if path and isinstance(path[0], int):  # n8n makes one item of each value of a list
                    item, path = f"all()[{path[0]}]", path[1:]
                one = f"$('{name}').{item}.json" + "".join(f"[{key}]" if isinstance(key, int) else f".{key}" if re.fullmatch(r"[A-Za-z_]\w*", key) else f"[{json.dumps(key)}]" for key in path)
                found = f"($('{name}').isExecuted ? {one} : {found})" if found else one
            return f"JSON.stringify({found})" if value.as_json else found
        if isinstance(value, Text):
            return " + ".join(self.js(part) for part in value.parts)
        return json.dumps(value, ensure_ascii=False).replace("}}", "}\\u007d").replace("{{", "{\\u007b")

    def text(self, value: Value, address: bool = False) -> str:
        """A parameter. In an address, each value is encoded."""
        if all(isinstance(part, str) for part in parts(value)):
            return _plain(value)
        return "=" + "".join(part if isinstance(part, str) else "{{ " + (f"encodeURIComponent({self.js(part)})" if address else self.js(part)) + " }}" for part in parts(value))

    def tree(self, value: Any) -> str:
        return "=" + self.json(value)

    def json(self, value: Any, level: int = 0) -> str:
        """JSON with an expression at each place of a value that is only known in the run."""
        space = "  " * (level + 1)
        if isinstance(value, dict) and value:
            return "{\n" + ",\n".join(f"{space}{json.dumps(key, ensure_ascii=False)}: {self.json(item, level + 1)}" for key, item in value.items()) + "\n" + "  " * level + "}"
        if isinstance(value, list) and value:
            return "[" + ", ".join(self.json(item, level + 1) for item in value) + "]"
        return "{{ JSON.stringify(" + self.js(value) + ") }}" if isinstance(value, (Ref, Text)) else self.js(value)

    def rule(self, item: Condition) -> dict[str, Any]:
        rows = list(item.parts) if isinstance(item, Logic) and item.op != "not" else [item]
        flat = [self.test(row) for row in rows]
        if any(row is None for row in flat):
            flat = [{"leftValue": "={{ " + self.logic(item) + " }}", "rightValue": True, "operator": {"type": "boolean", "operation": "true", "singleValue": True}}]
        return {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2}, "conditions": [{"id": str(number), **row} for number, row in enumerate(flat) if row],
                "combinator": "or" if isinstance(item, Logic) and item.op == "or" and len(flat) == len(rows) else "and"}

    def test(self, item: Condition) -> dict[str, Any] | None:
        negative = isinstance(item, Logic) and item.op == "not" and isinstance(item.parts[0], Test)
        if isinstance(item, Logic) and negative:
            item = item.parts[0]
        if not isinstance(item, Test):
            return None
        words = {"==": ("equals", "notEquals"), "!=": ("notEquals", "equals"), "contains": ("contains", "notContains"), "starts": ("startsWith", "notStartsWith"), "ends": ("endsWith", "notEndsWith"),
                 "matches": ("regex", "notRegex"), "exists": ("exists", "notExists"), "empty": ("empty", "notEmpty"), "true": ("true", "false"), ">": ("gt", "lte"), "<": ("lt", "gte"), ">=": ("gte", "lt"), "<=": ("lte", "gt")}
        kind = "boolean" if item.op == "true" or isinstance(item.right, bool) else "number" if isinstance(item.right, (int, float)) else "string"
        operator: dict[str, Any] = {"type": kind, "operation": words[item.op][negative]}
        if item.op in ("exists", "empty", "true"):
            operator["singleValue"] = True
        return {"leftValue": "={{ " + self.js(item.left) + " }}", "rightValue": item.right if isinstance(item.right, (int, float)) else self.text(item.right) if item.right is not None else "", "operator": operator}

    def logic(self, item: Condition) -> str:
        if isinstance(item, Logic):
            return f"!({self.logic(item.parts[0])})" if item.op == "not" else "(" + (" && " if item.op == "and" else " || ").join(self.logic(part) for part in item.parts) + ")"
        if not isinstance(item, Test):
            return json.dumps(item)
        left, right = self.js(item.left), self.js(item.right)
        match item.op:
            case "contains":
                return f"{left}.includes({right})"
            case "starts" | "ends":
                return f"String({left}).{item.op}With({right})"
            case "matches":
                return f"new RegExp({right}).test({left})"
            case "exists":
                return f"({left} != null)"
            case "empty":
                return f"!{left}"
            case "true":
                return f"[true, 'true'].includes({left})"
        return f"{left} {item.op}{'=' if item.op in ('==', '!=') else ''} {right}"


# GitHub Actions

class _Actions(_Writer):
    """One job with one step after the other. Each step has a condition that says if the step before it selected it."""

    several, texts = True, False

    def can(self, step: Step) -> bool:
        return step.kind in ("request", "set", "choose", "command", "join") and not any(item == Ref((NOW,)) or isinstance(item, Test) and item.op == "matches" for part in values(step) for item in walk(part))

    def write(self) -> str:
        import yaml

        rows: list[dict[str, Any]] = []
        self.before: dict[str, list[tuple[str, str | None]]] = {}
        for step in self.flow.steps:
            for edge in step.next:
                self.before.setdefault(edge.target, []).append((step.id, edge.case))
            row: dict[str, Any] = {"name": step.label, "id": step.id}
            ways = list(dict.fromkeys(f"steps.{name}.outputs.case == {_quoted(case)}" if case else f"steps.{name}.outcome == 'success'" for name, case in self.before.get(step.id, [])))
            if ways and not (len(rows) and len(ways) == 1 and "outcome" in ways[0] and "if" not in rows[-1] and rows[-1]["id"] == self.before[step.id][0][0]):
                row["if"] = " || ".join(ways)
            rows.append(row | self.body(step))
        if any(len(targets) > 1 for _, targets in self.flow.parallel_routes) or len(self.starts) > 1:
            self.open.append("the parallel branches run one after the other in this file. The result is the same")
        used = {str(self.secret(name)) for name in dict.fromkeys(step.connection for step in self.flow.steps if step.kind == "request") if self.flow.connections[name].secret_ref}
        head = [f"# {self.flow.name}, from unop.", "# In GitHub, == does not see a difference between small and capital letters.", *([f"# Set these secrets, each with the complete value of its header: {', '.join(sorted(used))}"] if used else [])]
        content = {"name": self.flow.name, "on": {"workflow_dispatch": {"inputs": {"event": {"description": "The event, as JSON", "required": False, "default": "{}"}}}}, "permissions": {},
                   "jobs": {"run": {"runs-on": "ubuntu-latest", "defaults": {"run": {"shell": "bash"}}, "steps": rows}}}

        class Dumper(yaml.SafeDumper):
            pass

        Dumper.add_representer(str, lambda dumper, value: dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None))
        shown: str = yaml.dump(content, Dumper=Dumper, sort_keys=False, allow_unicode=True, width=1000)
        return "\n".join(head) + "\n" + shown.replace("\n'on':", "\non:", 1)

    def secret(self, name: str) -> str:
        ref = str(self.flow.connections[name].secret_ref)
        return re.sub(r"\W+", "_", ref.removeprefix("env://") if ref.startswith("env://") else name).upper()

    def body(self, step: Step) -> dict[str, Any]:
        save = 'd=$(openssl rand -hex 16)\n{ echo "body<<$d"; cat "$out"; echo; echo "$d"; } >> "$GITHUB_OUTPUT"\n'
        file = f'out="$RUNNER_TEMP/{step.id}.json"\n'
        match step.kind:
            case "request":
                row, env = self.flow.connections[step.connection], dict[str, str]()
                lines = [f"curl --fail-with-body --silent --show-error --request {step.method}"]
                if row.secret_ref:
                    env["SECRET"] = f"${{{{ secrets.{self.secret(step.connection)} }}}}"
                    lines.append(f"--header {_shell(f'{row.secret_header or "Authorization"}: ')}\"$SECRET\"")
                lines += [f"--header {_shell(f'{name}: {value}')}" for name, value in row.headers.items()]
                address = ""
                for part in parts(self.url(step)):
                    if isinstance(part, str):
                        address += re.sub(r'([\\"$`])', r"\\\1", part)
                    else:
                        name = f"PART_{len(env)}"
                        env[name] = "${{ " + self.value(part) + " }}"
                        address += f"$(jq -rn --arg v \"${name}\" '$v|@uri')"
                for word, option in (("query", "--url-query"), ("form", "--data-urlencode")):
                    given = step.args.get(word)
                    for key, value in (given if isinstance(given, dict) else {}).items():
                        name = f"{word.upper()}_{len(env)}"
                        env[name] = self.text(value)
                        lines.append(f'{option} "{re.sub(r"[^A-Za-z0-9_.-]", lambda match: f"%{ord(match[0]):02X}", key)}=${name}"')
                if "json" in step.args:
                    env["BODY"] = self.tree(step.args["json"])
                    lines += ["--header 'Content-Type: application/json'", '--data "$BODY"']
                lines += ['--output "$out"', f'"{address}"']
                return {**({"env": env} if env else {}), "run": file + " \\\n  ".join(lines) + "\n" + save}
            case "set":
                return {"env": {"VALUE": self.tree(step.fields)}, "run": file + 'printf \'%s\' "$VALUE" > "$out"\n' + save}
            case "choose":
                rows = [f"({self.condition(condition)}) && {_quoted(case)}" if condition is not True else _quoted(case) for case, condition in step.cases]
                return {"env": {"CASE": "${{ " + " || ".join(rows) + " }}"}, "run": 'echo "case=$CASE" >> "$GITHUB_OUTPUT"\n'}
            case "command":
                script = str(step.fields).rstrip("\n").replace("${{", "$ {{")
                self.open.append(f"{step.id}: this command ran on {self.flow.connections[step.connection].base_url}. Here it runs on the runner of GitHub")
                return {"run": f"{file}(\n{script}\n) | tee \"$out.txt\"\njq -Rs '{{stdout: ., stderr: \"\", exit_code: 0}}' \"$out.txt\" > \"$out\"\n{save}"}
            case "join":
                return {"run": "true"}
        return {"run": f"# {step.note}\n" + "".join(f"# {line}\n" for line in _plain(step.prompt).replace("${{", "$ {{").splitlines()) + f"echo '::error::Write this step: {step.id}'\nexit 1\n"}

    def value(self, value: Value) -> str:
        if isinstance(value, Either):
            return f"({' || '.join(map(self.value, value.parts))})"
        if isinstance(value, Ref):
            rows = ["fromJSON(inputs.event)" if source == EVENT else f"fromJSON(steps.{source}.outputs.body || 'null')" for source in reversed(value.sources)]
            path = "".join(f"[{key}]" if isinstance(key, int) else f".{key}" if re.fullmatch(r"[A-Za-z_][\w-]*", key) else f"[{_quoted(key)}]" for key in value.path)
            found = " || ".join(row + path for row in rows)
            found = f"({found})" if len(rows) > 1 else found
            return f"toJSON({found})" if value.as_json else found
        if isinstance(value, Text):
            shape = "".join(part.replace("{", "{{").replace("}", "}}") if isinstance(part, str) else "\0" for part in value.parts)
            items = [part for part in value.parts if not isinstance(part, str)]
            for number in range(len(items)):
                shape = shape.replace("\0", f"{{{number}}}", 1)
            return f"format({', '.join([_quoted(shape), *map(self.value, items)])})"
        return _quoted(value) if isinstance(value, str) else json.dumps(value)

    def text(self, value: Value) -> str:
        return "".join(part.replace("${{", "$ {{") if isinstance(part, str) else "${{ " + self.value(part) + " }}" for part in parts(value))

    def tree(self, value: Any) -> str:
        if isinstance(value, dict):
            return "{" + ", ".join(f"{json.dumps(key, ensure_ascii=False)}: {self.tree(item)}" for key, item in value.items()) + "}"
        if isinstance(value, list):
            return "[" + ", ".join(map(self.tree, value)) + "]"
        return "${{ toJSON(" + self.value(value) + ") }}" if isinstance(value, (Ref, Text)) else json.dumps(value, ensure_ascii=False).replace("${{", "$\\u007b{")

    def condition(self, item: Condition) -> str:
        if isinstance(item, Logic):
            return f"!({self.condition(item.parts[0])})" if item.op == "not" else "(" + (" && " if item.op == "and" else " || ").join(self.condition(part) for part in item.parts) + ")"
        if not isinstance(item, Test):
            return json.dumps(item)
        left, right = self.value(item.left), self.value(item.right)
        match item.op:
            case "contains" | "starts" | "ends":
                return f"{'contains' if item.op == 'contains' else item.op + 'With'}({left}, {right})"
            case "exists":
                return f"{left} != null"
            case "empty":
                return f"!{left}"
            case "true":
                return f"({left} == true || {left} == 'true')"
        return f"{left} {item.op} {right}"


def _quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _shell(value: str) -> str:
    import shlex

    return shlex.quote(value)
