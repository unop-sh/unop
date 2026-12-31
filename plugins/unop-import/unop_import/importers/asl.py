"""AWS Step Functions: the Amazon States Language, with JSONPath, and the small part of JSONata that only names data."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft, Login
from ..expressions import dotted, literal
from ..ir import EVENT, Condition, Logic, Manual, Node, Operator, Ref, Step, Test, Unknown, Value, identifier, text, unique

SIGNS: dict[str, Operator] = {"Equals": "==", "GreaterThan": ">", "GreaterThanEquals": ">=", "LessThan": "<", "LessThanEquals": "<=", "Matches": "matches"}
type Path = tuple[str | int, ...]
type Data = dict[Path, tuple[str, Path]]  # a place in the input -> the step that made it, and the place in its output
type Ends = list[tuple[Step, str | None]]


def detect(data: Any) -> bool:
    data = _definition(data)
    return isinstance(data.get("States"), dict) and "StartAt" in data


def _definition(data: Any) -> Any:
    if isinstance(data.get("definition"), str):  # the answer of describe-state-machine
        import json

        return json.loads(data["definition"])
    return data


def split(data: Any) -> Iterable[tuple[str, Any]]:
    return [(str(data.get("name") or ""), _definition(data))]


def read(data: Any, draft: Draft) -> None:
    trigger = draft.trigger(draft.node("StartAt", "StartAt"), "manual", "a person or a different program starts it, with a JSON object as the event")
    if data.get("Comment"):
        draft.flow.notes.append(draft.scrub.text(str(data["Comment"]), "Comment"))
    first, _, _ = _Machine(draft).machine(data, {(): (EVENT, ())}, [])
    trigger.first = first


class _Machine:
    def __init__(self, draft: Draft) -> None:
        self.draft = draft
        self.rows: dict[tuple[int, str], Node] = {}

    def machine(self, data: Any, given: Data, ends: Ends) -> tuple[list[str], Ends, Data]:
        """The first steps, the open ends, and the data at the end."""
        states = data["States"]
        scope = id(data)
        for name, state in states.items():
            self.rows[scope, name] = self.draft.node(name, state.get("Type"))
        made: dict[str, tuple[list[str], Ends]] = {}
        inputs: dict[str, Data] = {data["StartAt"]: given}
        out: Ends = []
        last: Data = {}
        links: list[tuple[Step, str | None, str]] = []
        for name in _order(data):
            state = states[name]
            first, open_, after, more = self.state(scope, name, state, inputs.get(name, given))
            made[name] = first, open_
            for step, case, target in more:
                links.append((step, case, target))
                inputs.setdefault(target, dict(inputs.get(name, given)))
            if state.get("Next"):
                links += [(step, case, state["Next"]) for step, case in open_]
                inputs[state["Next"]] = {**inputs.get(state["Next"], {}), **after}
            else:
                out += open_
                last = {**last, **after}
        for step, case, target in links:
            for number in made.get(target, ([], []))[0]:
                self.draft.link(step, next(item for item in self.draft.flow.steps if item.id == number), case)
        for name in states:
            if name not in made:
                self.draft.manual(self.rows[scope, name], "Nothing leads to this state, or only an error", states[name], step=False)
        first = made[data["StartAt"]][0]
        for end, case in ends:
            for item in self.draft.flow.steps:
                if item.id in first:
                    self.draft.link(end, item, case)
        return first, out, last

    def state(self, scope: int, name: str, state: dict[str, Any], given: Data) -> tuple[list[str], Ends, Data, list[tuple[Step, str | None, str]]]:
        """The first steps, the open ends, the data after it, and the links of its choices."""
        draft, node, kind = self.draft, self.rows[scope, name], state.get("Type")
        given = _below(given, state.get("InputPath", "$"))
        inner: Data = {(): (EVENT, ("unknown",))} if state.get("InputPath", "$") is None else given
        for key, why in (("Catch", "The source has a way for errors here. In unop, a failed step stops the run and undoes its requests"), ("Retry", "The source repeats this state after an error. In unop, use retries= of @wf.step for a request that only reads")):
            if key in state:
                draft.flow.manual_items.append(Manual(node.label, why, str(draft.scrub.tree(state[key], node.label))))
        if kind == "Choice":
            used: set[str] = set()
            step = draft.step(node, "choose")
            more: list[tuple[Step, str | None, str]] = []
            for row in state.get("Choices") or []:
                case = unique(identifier(str(row.get("Next")), "case"), used)
                step.cases.append((case, self.condition(row, inner)))
                more.append((step, case, row["Next"]))
            if state.get("Default"):
                step.cases.append((case := unique("otherwise", used), True))
                more.append((step, case, state["Default"]))
            return [step.id], [], given, more
        if kind == "Parallel":
            split_ = draft.step(node, "join")
            ends: Ends = []
            result: Data = {(): (node.step or "", ("unknown",))}
            for number, branch in enumerate(state.get("Branches") or []):
                _, out, data = self.machine(branch, inner, [(split_, None)])
                ends += out
                result |= {(number, *place): made for place, made in data.items()}
            join = draft.step(draft.node(f"{name}: join", "Parallel"), "join")
            for end_, case_ in ends:
                draft.link(end_, join, case_)
            return [split_.id], [(join, None)], self.after(state, given, (join.id, ("unknown",)), result), []
        if kind in ("Task", "Pass") and (made := self.work(node, state, inner)):
            step, place = made
            if place == ("unknown",):  # a Pass state without a result gives its input
                return [step.id], [(step, None)], inner if state.get("ResultPath", "$") == "$" else self.after(state, given, (step.id, place), inner), []
            if step.kind == "approve":
                denied = [(step, "denied", str(row["Next"])) for row in state.get("Catch") or [] if row.get("ErrorEquals") == ["Denied"]]
                return [step.id], [(step, "granted")], self.after(state, given, (step.id, place)), list(denied)
            return [step.id], [(step, None)], self.after(state, given, (step.id, place)), []
        if kind == "Succeed":
            step = draft.step(node, "join")
        elif kind == "Fail":
            draft.flow.manual_items.append(Manual(node.label, "The source ends the run as failed here. unop ends it with success: raise an error in this step"))
            step = draft.step(node, "set", fields={"failed": draft.clean(str(state.get("Cause") or state.get("Error") or "failed"), node.label)})
        else:
            why = {"Wait": "A pause. unop has no step that waits: use a trigger for the second part", "Map": "A loop. Write it as a for statement in this step"}.get(str(kind), "An AWS service. Write a request to an address of your own, because unop has no signature of AWS")
            open_ = draft.manual(node, why, {key: value for key, value in state.items() if key not in ("Next", "End")})
            assert open_
            step = open_
            for name_, row in ((state.get("ItemProcessor") or state.get("Iterator") or {}).get("States") or {}).items():
                draft.manual(draft.node(name_, row.get("Type")), "A part of a loop", row, step=False)
        return [step.id], [(step, None)], self.after(state, given, (step.id, ())), []

    def after(self, state: dict[str, Any], given: Data, made: tuple[str, Path], parts: Data | None = None) -> Data:
        """The data after a state: ResultPath says where its output goes."""
        place = state.get("ResultPath", "$")
        if place is None:
            return given
        if "ResultSelector" in state or state.get("OutputPath", "$") != "$":
            made = (made[0], ("unknown", *made[1]))
        path = _path(place) or ()
        inside = {} if parts is None or "ResultSelector" in state or state.get("OutputPath", "$") != "$" else {(*path, *key): value for key, value in parts.items() if key}
        return {(): made, **inside} if not path else {**{key: value for key, value in given.items() if key[:len(path)] != path}, path: made, **inside}

    def work(self, node: Node, state: dict[str, Any], given: Data) -> tuple[Step, Path] | None:
        draft, resource = self.draft, str(state.get("Resource") or "")
        rows = state.get("Parameters") if "Parameters" in state else state.get("Arguments")
        if state.get("Type") == "Pass":
            result = state["Result"] if "Result" in state else state["Output"] if "Output" in state else rows
            if result is None:
                step = draft.step(node, "join")
                return step, ("unknown",)
            step = draft.step(node, "set", fields=draft.clean(self.value(result, given), node.label))
            return step, ()
        if "http:invoke" in resource and isinstance(rows, dict):
            found: Any = self.value(rows, given)
            login = Login(draft.secret("http_token", node, "Authentication", who=rows.get("Authentication") or rows.get("InvocationConfig"))) if rows.get("Authentication") or rows.get("InvocationConfig") else Login()
            made = draft.request(node, found.get("Method"), found.get("ApiEndpoint", ""), headers=found.get("Headers"), query=found.get("QueryParameters"), body=found.get("RequestBody"), login=login)
            return (made, ("\0body",)) if made else None
        if "waitForTaskToken" in resource and re.search(r"approv", node.label + resource + str(state.get("Comment")) + str(rows), re.I):
            question = (rows or {}).get("Message") if isinstance(rows, dict) else None
            asked = self.value(question, given) if isinstance(question, dict) else {}
            step = draft.step(node, "approve", prompt=asked.get("question") if isinstance(asked, dict) and asked.get("question") else f"{node.label}?")
            step.cases = [("granted", True), ("denied", True)]
            return step, ()
        return None

    def value(self, raw: Any, given: Data) -> Value:
        """Parameters: a key with .$ at its end has a path."""
        if isinstance(raw, dict):
            return {key.removesuffix(".$"): self.resolve(value, given) if key.endswith(".$") and isinstance(value, str) else self.value(value, given) for key, value in raw.items()}
        if isinstance(raw, list):
            return [self.value(item, given) for item in raw]
        if isinstance(raw, str) and (match := re.fullmatch(r"\s*\{%(.*)%\}\s*", raw, re.S)):
            source = match[1].strip()
            path = dotted(source.removeprefix("$states.input").removeprefix(".")) if source.startswith("$states.input.") else None
            return self.find(path, given, source) if path is not None else Unknown(source)
        return raw  # type: ignore[no-any-return]

    def resolve(self, source: str, given: Data) -> Value:
        if match := re.fullmatch(r"States\.Format\((.*)\)", source.strip(), re.S):
            from ..expressions import divide

            first, *rest = [item.strip() for item in divide(match[1], ",")]
            shape = literal(first)
            pieces = [re.sub(r"\\([{}])", r"\1", piece) for piece in re.split(r"(?<!\\)\{\}", shape)] if isinstance(shape, str) else []
            if len(pieces) == len(rest) + 1:
                found: list[Any] = [pieces[0]]
                for item, piece in zip(rest, pieces[1:]):
                    value = literal(item)
                    value = self.resolve(item, given) if value is ... else str(value)
                    found += [value if isinstance(value, (Ref, Unknown, str)) else Unknown(item), piece]
                return text(*found)
        path = _path(source)
        return Unknown(source) if path is None else self.find(path, given, source)

    def find(self, path: Path, given: Data, source: str) -> Value:
        place = max((key for key in given if path[:len(key)] == key), key=len, default=None)
        if place is None:
            return Unknown(source)
        step, base = given[place]
        rest = (*base, *path[len(place):])
        if base[:1] == ("\0body",):
            if path[len(place):][:1] != ("ResponseBody",):
                return Unknown(source)
            rest = path[len(place) + 1:]
        return Unknown(source) if "unknown" in rest[:1] else Ref((step,), rest)

    def condition(self, row: dict[str, Any], given: Data) -> Condition:
        for word in ("And", "Or"):
            if word in row:
                return Logic("and" if word == "And" else "or", tuple(self.condition(item, given) for item in row[word]))
        if "Not" in row:
            return Logic("not", (self.condition(row["Not"], given),))
        if "Condition" in row:  # JSONata
            from ..expressions import comparison

            source = str(row["Condition"]).strip().removeprefix("{%").removesuffix("%}").strip()
            source = re.sub(r"(?<![=!<>])=(?!=)", "==", re.sub(r"\band\b", "&&", re.sub(r"\bor\b", "||", source)))
            return comparison(source, lambda part: self.value("{% " + part + " %}", given))
        left = self.resolve(str(row.get("Variable", "")), given)
        for key, right in row.items():
            if key in ("Variable", "Next", "Comment"):
                continue
            if key == "IsPresent":
                return Test("exists", left) if right else Logic("not", (Test("exists", left),))
            if key == "IsNull":
                return Logic("not", (Test("exists", left),)) if right else Test("exists", left)
            match = re.fullmatch(r"(?:String|Numeric|Boolean|Timestamp)(Equals|GreaterThan|GreaterThanEquals|LessThan|LessThanEquals|Matches)(Path)?", key)
            if match:
                if match[1] == "Matches" and not match[2] and (simple := re.fullmatch(r"(\*?)([^*\\]+)(\*?)", str(right))) and (simple[1] or simple[3]):
                    return Test("contains" if simple[1] and simple[3] else "ends" if simple[1] else "starts", left, simple[2])
                if match[1] == "Matches":
                    right = "^" + ".*".join(map(re.escape, str(right).split("*"))) + "$"
                return Test(SIGNS[match[1]], left, self.resolve(right, given) if match[2] else right)
            return Unknown(f"{row.get('Variable')} {key} {right}")
        return Unknown(str(row))


def _path(source: Any) -> Path | None:
    if not isinstance(source, str) or not source.startswith("$") or source.startswith("$$"):
        return None
    return dotted(source[1:].removeprefix(".")) if len(source) > 1 else ()


def _below(given: Data, path: Any) -> Data:
    """InputPath: a part of the data is now all data."""
    place = _path(path)
    if not place:
        return given
    base = max((key for key in given if place[:len(key)] == key), key=len, default=None)
    if base is None:
        return {}
    step, start = given[base]
    return {(): (step, (*start, *place[len(base):]))}


def _order(data: Any) -> list[str]:
    """Each state after the states before it, as far as there is no loop."""
    states, found, seen = data["States"], [], set()

    def targets(state: dict[str, Any]) -> list[str]:
        return [*([state["Next"]] if state.get("Next") else []), *(row["Next"] for row in state.get("Choices") or []), *(row["Next"] for row in state.get("Catch") or [] if row.get("ErrorEquals") == ["Denied"]), *([state["Default"]] if state.get("Default") else [])]

    stack = [(data["StartAt"], iter(targets(states[data["StartAt"]])))]
    seen.add(data["StartAt"])
    while stack:
        name, rest = stack[-1]
        target = next(rest, None)
        if target is None:
            found.append(name)
            stack.pop()
        elif target in states and target not in seen:
            seen.add(target)
            stack.append((target, iter(targets(states[target]))))
    return found[::-1]
