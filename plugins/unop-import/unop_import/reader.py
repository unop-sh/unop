"""Read a workflow.py of unop into the common form. It reads the syntax tree only: the code of the workflow never runs.

A step of plain requests, values, conditions, approvals, and questions to a model is converted. All other Python becomes a part that a person must write in the new format.
"""

import ast
import re
from pathlib import Path
from typing import Any

from unop import policy
from unop.manifest import Manifest, ManifestError, authored, load
from unop.routes import END, RouteTable, edges

from .ir import EVENT, NOW, VARS, Condition, Connection, Edge, Either, ImportProblem, Logic, Ref, Step, Test, Text, Unknown, Value, WorkflowIR, parts, text, unique

COMPARE: dict[type[ast.cmpop], Any] = {ast.Eq: "==", ast.NotEq: "!=", ast.Gt: ">", ast.Lt: "<", ast.GtE: ">=", ast.LtE: "<="}
type Function = ast.FunctionDef | ast.AsyncFunctionDef


class _Hard(Exception):
    """Python that has no equal in other formats."""


def read(workflow: Path) -> WorkflowIR:
    try:
        manifest = load(workflow)
        source = workflow.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (ManifestError, OSError, SyntaxError, UnicodeDecodeError) as error:
        raise ImportProblem(str(error)) from error
    if problem := policy.invalid(authored(manifest)):  # what 'unop check' refuses must not go into a script of a different product
        raise ImportProblem(problem)
    return _Reader(manifest, source, tree).read()


class _Reader:
    def __init__(self, manifest: Manifest, source: str, tree: ast.Module) -> None:
        self.table: Any = dict(manifest.data)
        self.manifest, self.source, self.lines = manifest, source, source.splitlines()
        self.functions: dict[str, Function] = {}
        self.main = False
        self.fixed: list[str] = []
        for node in tree.body:
            for call in node.decorator_list if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ():
                assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                shown = ast.unparse(call.func if isinstance(call, ast.Call) else call)
                self.main |= shown == "wf.main"
                if shown == "wf.step":
                    given = [*call.args[:1], *(word.value for word in call.keywords if word.arg in ("id", "step_id", "name"))] if isinstance(call, ast.Call) else []
                    name = given[0].value if given and isinstance(given[0], ast.Constant) else node.name
                    self.functions[str(name)] = node
        self.flow = WorkflowIR(manifest.name, "unop")
        table: Any = self.table.get("vars") or {}
        self.flow.vars = {name: value for name, value in table.items() if name != "event"}
        self.used = set(self.functions)
        self.made: dict[str, Value] = {}  # a step of unop -> its output, as data of the steps of the new form
        self.first: dict[str, str] = {}
        self.last: dict[str, Step] = {}
        self.output: dict[str, dict[str, Any]] = {}  # a step that selects -> for each case, its output
        self.guards: dict[str, list[tuple[str, str | None]]] = {}

    def read(self) -> WorkflowIR:
        for name, row in (self.table.get("connections") or {}).items():
            self.flow.connections[name] = Connection(name, str(row.get("base_url", "")).rstrip("/"), None, row.get("type", "http"), row.get("secret_ref"), row.get("secret_header"), dict(row.get("headers") or {}))
        if runner := self.table.get("runner"):
            self.flow.runner = (str(runner), str(self.table.get("model") or ""), {})
        if not self.functions:
            raise ImportProblem("the workflow has no step")
        for name, function in self.functions.items():
            self.step(name, function)
        self.link()
        if self.fixed:
            self.flow.notes.append(f"the values of [vars] are now fixed in the file: {', '.join(self.fixed)}")
        if self.main:
            self.flow.notes.append("@wf.main selects the steps with Python. The file has all steps, one after the other")
        return self.flow

    # Steps

    def step(self, name: str, function: Function) -> None:
        count = len(self.flow.steps)
        try:
            steps, made = _Body(self, name, function).read()
        except _Hard as error:
            del self.flow.steps[count:]
            shown = ast.get_source_segment(self.source, function) or ""
            steps, made = [Step(name, name, "manual", "Python", note=str(error), prompt=shown)], Ref((name,))
        self.flow.steps += steps
        self.made[name], self.first[name], self.last[name] = made, steps[0].id, steps[-1]

    def link(self) -> None:
        names = list(self.functions)
        for one, two in ((step, after) for step, after in zip(self.flow.steps, self.flow.steps[1:]) if after.type == step.type and after.type in names):
            one.next.append(Edge(two.id))  # the parts of one step of unop
        if self.guards:
            for name, before in self.guards.items():
                for source, case in before:
                    self.last[source].next.append(Edge(self.first[name], case))
            return
        routes: list[RouteTable] = list(self.manifest.routes)
        ways = edges(routes, names)
        for name in names:
            rows = [(None if edge.route is None else routes[edge.route], edge.target) for edge in ways if edge.source == name]
            last = self.last[name]
            if name in self.output:  # each case has a known output, thus the route of each case is known
                for case, output in self.output[name].items():
                    rule = next((rule for rule, _ in rows if rule is None or rule.field is None or "equals" in rule.model_fields_set and _at(output, rule.field) == rule.equals), None)
                    last.next += [Edge(self.first[target], case) for rule_, target in rows if rule_ is rule and target != END]
                continue
            if all(rule is None or rule.field is None for rule, _ in rows):
                last.next += [Edge(self.first[target]) for _, target in rows if target != END]
                continue
            choose = Step(unique(f"{name}_route", self.used), name, "choose", "routes")
            self.flow.steps.insert(self.flow.steps.index(last) + 1, choose)
            last.next.append(Edge(choose.id))
            cases: dict[int, str] = {}
            for rule, target in rows:
                if id(rule) not in cases:
                    cases[id(rule)] = f"case_{len(cases) + 1}" if rule and rule.field else "otherwise"
                    choose.cases.append((cases[id(rule)], self.rule(name, rule)))
                if target != END:
                    choose.next.append(Edge(self.first[target], cases[id(rule)]))
            choose.cases.sort(key=lambda row: row[0] == "otherwise")
            if choose.cases[-1][0] != "otherwise":
                choose.cases.append(("otherwise", True))

    def rule(self, name: str, rule: RouteTable | None) -> Condition:
        if rule is None or rule.field is None:
            return True
        left = self.data(name, tuple(rule.field.split(".")))
        if rule.in_ is not None:
            return Logic("or", tuple(Test("==", left, value) for value in rule.in_))
        if rule.exists is not None:
            return Test("exists", left) if rule.exists else Logic("not", (Test("exists", left),))
        return Test(">", left, rule.gt) if rule.gt is not None else Test("<", left, rule.lt) if rule.lt is not None else Test("==", left, rule.equals)

    # Data

    def data(self, name: str, path: tuple[str | int, ...]) -> Value:
        """A value of the output of a step of unop."""
        if name == "event":
            return Ref((EVENT,), path)
        return _inside(self.made[name], path, name) if name in self.made else Unknown(f"the output of {name}")

    def several(self, names: tuple[str, ...], path: tuple[str | int, ...]) -> Value:
        found = [self.data(name, path) for name in names]
        if len(found) == 1:
            return found[0]
        good = [item for item in found if isinstance(item, Ref)]
        if len(good) == len(found) and len({item.path for item in good}) == 1:
            return Ref(tuple(source for item in good for source in item.sources), good[0].path)
        return Unknown(f"the last output of {', '.join(names)}")

    def vars(self, path: tuple[str | int, ...]) -> Value:
        """The values of [vars] go into the new file: other formats have no such table."""
        if path[:1] == ("event",):
            return Ref((EVENT,), path[1:])
        found: Any = self.flow.vars
        for key in path:
            if not (isinstance(found, dict) and key in found or isinstance(found, list) and isinstance(key, int) and key < len(found)):
                return Unknown(f"the variable {'.'.join(map(str, path))}")
            found = found[key]  # type: ignore[index]
        if (name := str(path[0])) not in self.fixed:
            self.fixed.append(name)
        return found  # type: ignore[no-any-return]


def _at(output: Any, field: str) -> Any:
    for name in field.split("."):
        output = output.get(name) if isinstance(output, dict) else None
    return output


def _inside(value: Any, path: tuple[str | int, ...], name: str) -> Value:
    for number, key in enumerate(path):
        if isinstance(value, Ref):
            return Ref(value.sources, (*value.path, *path[number:]))
        if not (isinstance(value, dict) and key in value or isinstance(value, list) and isinstance(key, int) and key < len(value)):
            return value if isinstance(value, Unknown) else Unknown(f"{'.'.join(map(str, path))} of {name}")
        value = value[key]  # type: ignore[index]
    return value  # type: ignore[no-any-return]


class _Body:
    """The body of one step."""

    def __init__(self, reader: _Reader, name: str, function: Function) -> None:
        self.reader, self.name, self.function = reader, name, function
        self.names: dict[str, Value] = {}
        self.replies: dict[str, Value] = {}  # the answer of a request, before .body
        self.steps: list[Step] = []
        self.cases: list[tuple[Condition, ast.expr | None]] = []
        self.granted = ""

    def read(self) -> tuple[list[Step], Value]:
        result: ast.expr | None = None
        for node in self.function.body:
            if result is not None or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) or isinstance(node, (ast.Pass, ast.Import, ast.ImportFrom)):
                continue
            if isinstance(node, ast.Return):
                result = node.value or ast.Constant(None)
            elif isinstance(node, ast.If):
                self.branch(node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr)):
                self.assign(node)
            else:
                raise _Hard(f"line {node.lineno}: {type(node).__name__.lower()} has no equal")
        return self.close(result)

    def close(self, result: ast.expr | None) -> tuple[list[Step], Value]:
        """The last step has the name of the step of unop. The steps before it have a number."""
        reader, made = self.reader, self.value(result) if result is not None and not self.cases and not self.granted else None
        if self.granted:
            yes, no = self.outputs(result)
            self.steps[-1].cases = [("granted", True), ("denied", True)]
            reader.output[self.name] = {"granted": yes, "denied": no}
            made = Unknown(f"the answer of the person in {self.name}")
        elif self.cases:
            rows = [*self.cases, (True, result)]
            step = Step(self.name, self.name, "choose", self.name)
            outputs: dict[str, Any] = {}
            for number, (condition, node) in enumerate(rows, 1):
                output = self.value(node) if node is not None else None
                if any(isinstance(item, (Ref, Unknown, Text)) for item in _leaves(output)):
                    raise _Hard("it selects between values that are only known in the run")
                word = next(iter(output.values()), None) if isinstance(output, dict) and len(output) == 1 else None
                case = unique(re.sub(r"\W+", "_", word).strip("_") if isinstance(word, str) and re.search(r"\w", word) else f"case_{number}", set(outputs))
                step.cases.append((case, condition))
                outputs[case] = output
            self.steps.append(step)
            reader.output[self.name] = outputs
            made = Unknown(f"the case of {self.name}")
        elif not self.steps:
            joins = result is None or isinstance(result, ast.Constant) and result.value is None
            self.steps.append(Step(self.name, self.name, "join" if joins else "set", self.name, fields=made))
            made = Ref((self.name,)) if not joins else None
        old = {step.id: f"{self.name}_{number}" for number, step in enumerate(self.steps[:-1], 1)} | {self.steps[-1].id: self.name}
        from .ir import change

        def rename(item: Any) -> Any:
            return Ref(tuple(old.get(source, source) for source in item.sources), item.path, item.as_json) if isinstance(item, Ref) else item

        for step in self.steps:
            step.id, step.type = old[step.id], self.name
            reader.used.add(step.id)
            step.path, step.args, step.fields, step.prompt = change(step.path, rename), change(step.args, rename), change(step.fields, rename), change(step.prompt, rename)
            step.cases = [(name, change(condition, rename)) for name, condition in step.cases]
        return self.steps, change(made, rename)

    def outputs(self, node: ast.expr | None) -> tuple[Any, Any]:
        """The output for yes, and for no."""
        def pick(item: ast.expr, yes: bool) -> Any:
            if isinstance(item, ast.IfExp) and isinstance(item.test, ast.Name) and item.test.id == self.granted:
                return pick(item.body if yes else item.orelse, yes)
            if isinstance(item, ast.Name) and item.id == self.granted:
                return yes
            if isinstance(item, ast.Dict):
                return {key.value: pick(value, yes) for key, value in zip(item.keys, item.values) if isinstance(key, ast.Constant)}
            return self.value(item)

        return (pick(node, True), pick(node, False)) if node is not None else (None, None)

    def branch(self, node: ast.If) -> None:
        body = node.body
        if len(body) == 1 and isinstance(body[0], ast.Raise) and not node.orelse:
            if ast.unparse(node.test).endswith("['exit_code']"):
                return  # each format stops itself after a command that failed
            raise _Hard(f"line {node.lineno}: a check that stops the run")
        test = node.test.operand if isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not) else None
        if isinstance(test, ast.Call) and ast.unparse(test.func) == "reached":
            self.reader.guards[self.name] = [ast.literal_eval(item) for item in test.args[1:]]
            return
        if len(body) != 1 or not isinstance(body[0], ast.Return) or node.orelse:
            raise _Hard(f"line {node.lineno}: a condition with more than one return in it")
        self.cases.append((self.condition(node.test), body[0].value))

    def assign(self, node: ast.Assign | ast.AnnAssign | ast.Expr) -> None:
        value = node.value
        target = "_" if isinstance(node, ast.Expr) else ast.unparse(node.targets[0] if isinstance(node, ast.Assign) else node.target)
        if value is None or not target.isidentifier() or isinstance(node, ast.Assign) and len(node.targets) > 1 or self.cases:
            raise _Hard(f"line {node.lineno}: this statement has no equal")
        body = isinstance(value, ast.Attribute) and value.attr == "body"
        call = value.value if isinstance(value, ast.Attribute) and body else value
        if not isinstance(call, ast.Await):
            self.names[target] = self.value(value)
            return
        if not isinstance(call.value, ast.Call):
            raise _Hard(f"line {node.lineno}: this await has no equal")
        what, args, words = ast.unparse(call.value.func), call.value.args, {word.arg or "": word.value for word in call.value.keywords}
        step = Step(f"\0{len(self.steps)}", self.name, "request", self.name)
        if what == "ctx.request":
            found = self.request(step, args, words, node.lineno)
            if found is not None:
                self.names[target] = found
                return
            (self.names if body else self.replies)[target] = Ref((step.id,))
        elif what == "ctx.approve":
            step.kind, step.prompt, self.granted = "approve", self.value(args[0]) if args else self.name, target
        elif what == "ctx.agent.run":
            step.kind, step.prompt = "agent", self.value(args[0] if args else words["prompt"])
            kind = ast.unparse(words["output_type"]) if "output_type" in words else "str"
            if kind != "str":
                step.answer = self.fields(kind)
            self.names[target] = Ref((step.id,), ("output",))
        else:
            raise _Hard(f"line {node.lineno}: {what} has no equal")
        self.steps.append(step)

    def request(self, step: Step, args: list[ast.expr], words: dict[str, ast.expr], line: int) -> Unknown | None:
        found = [self.value(item) for item in args[:3]]
        if len(found) < 3 or not isinstance(found[0], str) or not isinstance(found[1], str) or found[0] not in self.reader.flow.connections:
            raise _Hard(f"line {line}: a request without a literal connection")
        if found[0] == "not_converted":  # a part that unop-import left open
            note = next((row.partition("Python: ")[2] or row.partition("TODO: ")[2] for row in reversed(self.reader.lines[:line - 1]) if row.strip().startswith("# TODO")), "a part that nobody converted")
            if str(found[2]).count("/") < 2:
                raise _Hard(note.strip())
            return Unknown(note.strip())
        step.connection, step.method = found[0], found[1].upper()
        path = found[2]
        step.path = Text(parts(path))
        step.args = {name: self.value(value) for name, value in words.items() if name not in ("undo", "irreversible", "undo_data", "timeout", "key")}
        kind = self.reader.flow.connections[step.connection].type
        if kind == "ssh":
            step.kind = "command"
            script = re.fullmatch(r"sh (unop-scripts/[a-z0-9_]+\.sh)", path) if isinstance(path, str) else None
            file = self.reader.manifest.workflow_path.parent / script[1] if script else None
            step.fields = file.read_text(encoding="utf-8") if file and file.is_file() else path
        elif kind != "http" or set(step.args) - {"json", "form", "query"}:
            raise _Hard(f"line {line}: a request of the type {kind}" + (f" with {', '.join(step.args)}" if step.args else ""))
        return None

    def fields(self, name: str) -> dict[str, str]:
        found = re.search(rf"(?m)^class {re.escape(name)}\(BaseModel\):\n((?:[ \t]+.*\n|\n)+)", self.reader.source)
        return dict(re.findall(r"(?m)^\s+(\w+): ([^=\n]+?)\s*(?:=.*)?$", found[1])) if found else {}

    # Expressions

    def value(self, node: ast.expr) -> Value:
        hard = Unknown(ast.unparse(node))
        match node:
            case ast.Constant(value=value):
                return value if value is None or isinstance(value, (str, int, float, bool)) else hard
            case ast.Name(id=name):
                return self.names.get(name, hard)
            case ast.Dict():
                if any(not isinstance(key, ast.Constant) for key in node.keys):
                    return hard
                return {str(key.value): self.value(value) for key, value in zip(node.keys, node.values) if isinstance(key, ast.Constant)}
            case ast.List() | ast.Tuple():
                return [self.value(item) for item in node.elts]
            case ast.JoinedStr():
                pieces: list[Any] = []
                for part in node.values:
                    if isinstance(part, ast.FormattedValue) and (part.format_spec or part.conversion != -1):
                        return hard
                    found = self.value(part.value if isinstance(part, ast.FormattedValue) else part)
                    if isinstance(found, (dict, list)):
                        return hard
                    pieces += parts(found)
                return text(*pieces)
            case ast.BinOp(op=ast.Add()):
                left, right = self.value(node.left), self.value(node.right)
                return text(*parts(left), *parts(right)) if isinstance(left, (str, Text)) or isinstance(right, (str, Text)) else hard
            case ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=int() | float() as number)):
                return -number
            case ast.Attribute(value=ast.Name(id=name), attr="body") if name in self.replies:
                return self.replies[name]
            case ast.Attribute(attr=attr) if isinstance(found := self.value(node.value), Ref) and found.path == ("output",):
                return Ref(found.sources, (*found.path, attr))  # a field of the answer of a model
            case ast.Subscript(slice=ast.Constant(value=str() | int() as key)):
                if ast.unparse(node.value) == "ctx.vars":
                    return self.reader.vars((key,)) if key != "event" else Ref((EVENT,))
                inner = self.value(node.value)
                return _inside(inner, (key,), ast.unparse(node.value)) if isinstance(inner, (Ref, dict, list)) else hard
            case ast.Subscript(slice=ast.Slice(lower=None, upper=ast.Constant(value=1000), step=None)):
                return self.value(node.value)  # the text of an approval has a limit in unop
            case ast.Call():
                return self.call(node, hard)
        return hard

    def call(self, node: ast.Call, hard: Unknown) -> Value:
        what = ast.unparse(node.func)
        if what in ("quote", "str", "ctx.output", "json.dumps") and node.args:
            inner = self.value(node.args[0])
            if what == "ctx.output":
                return self.reader.data(inner, ()) if isinstance(inner, str) else hard
            return Ref(inner.sources, inner.path, True) if what == "json.dumps" and isinstance(inner, Ref) else inner if what != "json.dumps" and not isinstance(inner, (dict, list)) else hard
        if what == "either" and all(isinstance(item, ast.Lambda) for item in node.args):
            return Either(tuple(self.value(item.body) for item in node.args if isinstance(item, ast.Lambda)))
        if ast.unparse(node) == "datetime.fromtimestamp(ctx.now(), UTC).isoformat()":
            return Ref((NOW,))
        if what in ("value", "has") and len(node.args) > 1:
            try:
                names, *path = [ast.literal_eval(item) for item in node.args[1:]]
            except ValueError:
                return hard
            return self.reader.several((names,) if isinstance(names, str) else tuple(names), tuple(path))
        if isinstance(node.func, ast.Attribute) and node.func.attr == "model_dump" and isinstance(found := self.value(node.func.value), Ref):
            return found
        return hard

    def condition(self, node: ast.expr) -> Condition:
        hard = Unknown(ast.unparse(node))
        match node:
            case ast.Constant(value=bool() as value):
                return value
            case ast.BoolOp():
                if isinstance(node.op, ast.And) and len(node.values) == 2 and isinstance(node.values[0], ast.Call) and ast.unparse(node.values[0].func) == "has":
                    left = self.value(node.values[0])
                    if left == self.value(node.values[1]):  # has(x) and x: it is not empty
                        return Logic("not", (Test("empty", left),))
                return Logic("and" if isinstance(node.op, ast.And) else "or", tuple(map(self.condition, node.values)))
            case ast.UnaryOp(op=ast.Not()):
                inner = self.condition(node.operand)
                return inner.parts[0] if isinstance(inner, Logic) and inner.op == "not" else Logic("not", (inner,))
            case ast.Call(func=ast.Attribute(attr="startswith" | "endswith" as word)) if len(node.args) == 1 and isinstance(node.func, ast.Attribute):
                return Test("starts" if word == "startswith" else "ends", self.value(node.func.value), self.value(node.args[0]))
            case ast.Call() if ast.unparse(node.func) == "has":
                return Test("exists", self.value(node))
            case ast.Compare(ops=[op], comparators=[right]):
                left_, other = self.value(self.number(node.left)), self.value(self.number(right))
                if isinstance(op, (ast.Is, ast.IsNot)) and other is None:
                    if isinstance(node.left, ast.Call) and ast.unparse(node.left.func) == "re.search":
                        found: Condition = Test("matches", self.value(node.left.args[1]), self.value(node.left.args[0]))
                    else:
                        found = Test("exists", left_)
                    return found if isinstance(op, ast.IsNot) else Logic("not", (found,))
                if isinstance(op, (ast.In, ast.NotIn)):
                    if other == [True, "true"]:
                        found = Test("true", left_)
                    elif isinstance(other, list):
                        found = Logic("or", tuple(Test("==", left_, item) for item in other))
                    else:
                        found = Test("contains", other, left_)
                    return found if isinstance(op, ast.In) else Logic("not", (found,))
                return Test(COMPARE[type(op)], left_, other) if type(op) in COMPARE else hard
        return hard

    def number(self, node: ast.expr) -> ast.expr:
        """float(x) and int(x) before a comparison."""
        return node.args[0] if isinstance(node, ast.Call) and ast.unparse(node.func) in ("float", "int") and len(node.args) == 1 else node


def _leaves(value: Any) -> list[Any]:
    from .ir import walk

    return list(walk(value))


__all__ = ["VARS", "read"]
