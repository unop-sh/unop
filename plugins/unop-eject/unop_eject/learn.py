"""Make rules from the agent calls of a journal. A rule covers only what the examples show."""

import json
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any, NamedTuple

from . import NUMBER, fill, match, text_of, tokens


class Example(NamedTuple):
    run_id: str
    step: str
    output_schema: str
    tools: tuple[str, ...]
    texts: tuple[str, ...]
    calls: tuple[tuple[str, Any, Any], ...]  # tool, arguments, result
    output: Any

    def streams(self) -> list[list[str]]:
        return [tokens(text) for text in (*self.texts, *(text_of(result) for _, _, result in self.calls))]

    def shape(self) -> tuple[Any, ...]:
        return self.output_schema, self.tools, tuple(name for name, _, _ in self.calls), tuple(map(len, self.streams()))


def _patterns(group: Sequence[Example]) -> tuple[list[list[str | int]], dict[int, list[str]]]:
    """Return the patterns of the streams, and for each slot the value of each example."""
    patterns: list[list[str | int]] = []
    slots: dict[int, list[str]] = {}
    for column in zip(*(example.streams() for example in group)):
        pattern: list[str | int] = []
        for values in zip(*column):
            if len(set(values)) == 1:
                if pattern and isinstance(pattern[-1], str):
                    pattern[-1] += values[0]
                else:
                    pattern.append(values[0])
            else:
                slots[len(slots) + 1] = list(values)
                pattern.append(len(slots))
        patterns.append(pattern)
    return patterns, slots


def _template(values: Sequence[Any], slots: Mapping[int, Sequence[str]], free: Collection[str], known: int, path: str = "") -> Any:
    """One value that gives the value of each example. Raise ValueError if the slots do not explain a difference.

    known: the highest slot ID that is available at this point.
    """
    first = values[0]
    if all(type(value) is type(first) and value == first for value in values):
        return first
    if all(isinstance(value, dict) and value.keys() == first.keys() for value in values):
        return {key: _template([value[key] for value in values], slots, free, known, f"{path}.{key}" if path else key) for key in first}
    if all(isinstance(value, list) and len(value) == len(first) for value in values):
        return [_template(list(items), slots, free, known, path) for items in zip(*values)]
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
        for id, column in slots.items():
            if id <= known and list(column) == [json.dumps(value) for value in values]:
                return {"$n": id}
    if all(isinstance(value, str) for value in values):
        if (path or "output") in free:  # a person said that the words do not matter: use those of the last example
            row = {column[-1]: id for id, column in reversed(list(slots.items())) if id <= known}
            return {"$": [row.get(token, token) for token in tokens(values[-1])]}
        rows = [tokens(value) for value in values]
        if len(set(map(len, rows))) == 1:
            parts: list[str | int] = []
            for column in zip(*rows):
                source = next((id for id, found in slots.items() if id <= known and list(found) == list(column)), None)
                if len(set(column)) > 1 and source is None:
                    raise ValueError(path)
                parts.append(column[0] if len(set(column)) == 1 else source)  # type: ignore[arg-type]
            return {"$": parts}
    raise ValueError(path)


def _compile(group: Sequence[Example], rows: Sequence[int], slots: Mapping[int, Sequence[str]], patterns: Sequence[Sequence[str | int]],
             free: Collection[str]) -> dict[str, Any]:
    """The calls and the output for some examples of a group."""
    own = {id: [column[row] for row in rows] for id, column in slots.items()}
    first, count = group[rows[0]], len(group[rows[0]].texts)
    known = [max([0, *(part for pattern in patterns[:end] for part in pattern if isinstance(part, int))]) for end in range(count, len(patterns) + 1)]
    calls = [{"tool": name, "args": _template([group[row].calls[index][1] for row in rows], own, (), known[index]), "result": list(patterns[count + index])}
             for index, (name, _, _) in enumerate(first.calls)]
    return {"calls": calls, "output": _template([group[row].output for row in rows], own, free, known[-1])}


def learn(examples: Sequence[Example], *, free: Collection[str] = (), minimum: int = 3) -> list[dict[str, Any]]:
    """One rule for each different behavior. Examples that contradict each other give no rule."""
    groups: dict[tuple[Any, ...], list[Example]] = defaultdict(list)
    for example in examples:
        groups[example.shape()].append(example)
    rules = []
    for group in groups.values():
        patterns, slots = _patterns(group)
        classes: list[list[int]] = []
        for row in range(len(group)):
            for rows in classes:
                try:
                    _compile(group, [*rows, row], slots, patterns, free)
                except ValueError:
                    continue
                rows.append(row)
                break
            else:
                classes.append([row])
        values = [{id: [column[row] for row in rows] for id, column in slots.items()} for rows in classes]
        for rows, own in zip(classes, values):
            limits: dict[str, Any] = {}
            for id, column in own.items():
                if all(NUMBER.fullmatch(value) for value in slots[id]):
                    numbers = [float(value) for value in column]
                    limits[str(id)] = {"range": [min(numbers), max(numbers)]}
                elif all(len(set(other[id])) >= minimum for other in values):  # each behavior was seen with many values: the value does not decide
                    limits[str(id)] = {"any": True}
                else:
                    limits[str(id)] = {"in": sorted(set(column))}
            first = group[rows[0]]
            rules.append({"step": first.step, "examples": len(rows), "output_schema": first.output_schema, "tools": list(first.tools),
                          "input": [list(pattern) for pattern in patterns[:len(first.texts)]], "limits": limits}
                         | _compile(group, rows, slots, patterns, free))
    return rules


def answer(rules: Sequence[Mapping[str, Any]], example: Example) -> tuple[Any, Any] | None:
    """What the rules do for the input of an example, or None if they ask the model."""
    found = []
    for rule in rules:
        if (rule["output_schema"], tuple(rule["tools"]), len(rule["input"])) != (example.output_schema, example.tools, len(example.texts)):
            continue
        slots: dict[str, str] | None = {}
        for pattern, text in zip(rule["input"], example.texts):
            part = match(pattern, text, rule["limits"])
            slots = None if part is None or slots is None else slots | part
        if slots is None:
            continue
        calls = []
        for index, step in enumerate(rule["calls"]):
            calls.append([step["tool"], fill(step["args"], slots)])
            part = match(step["result"], text_of(example.calls[index][2]), {}, check=False) if index < len(example.calls) else None
            if part is None:
                return None
            slots |= part
        found.append((calls, fill(rule["output"], slots)))
    return found[0] if found and all(item == found[0] for item in found) else None


def held_out(examples: Sequence[Example], *, free: Collection[str] = (), minimum: int = 3) -> tuple[int, int, int]:
    """Learn without each run, and then ask for that run. Return (the same answer, a different answer, asks the model)."""
    same = different = asks = 0
    for run_id in dict.fromkeys(example.run_id for example in examples):
        rules = learn([example for example in examples if example.run_id != run_id], free=free, minimum=minimum)
        for example in (item for item in examples if item.run_id == run_id):
            found = answer(rules, example)
            if found is None:
                asks += 1
            elif found[0] == [[name, args] for name, args, _ in example.calls] and _equal(found[1], example.output, free):
                same += 1
            else:
                different += 1
    return same, different, asks


def _equal(left: Any, right: Any, free: Collection[str], path: str = "") -> bool:
    if isinstance(left, dict) and isinstance(right, dict) and left.keys() == right.keys():
        return all(_equal(left[key], right[key], free, f"{path}.{key}" if path else key) for key in left)
    return bool(left == right) or ((path or "output") in free and isinstance(left, str) and isinstance(right, str))
