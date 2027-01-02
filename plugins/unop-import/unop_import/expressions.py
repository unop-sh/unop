"""Read the small and usual part of each expression language: data of an earlier step, texts, and comparisons.

Nothing here executes an expression. What it does not know stays an Unknown.
"""

import json
import re
from collections.abc import Callable
from typing import Any

from .ir import Condition, Either, Logic, Operator, Ref, Test, Text, Unknown, Value, parts, text

type Resolve = Callable[[str], Value]  # the text of one expression -> its value

ACCESS = re.compile(r"""\s*(?: \??\.?\[\s*(?: "([^"\\]*)" | '([^'\\]*)' | (\d+) )\s*\] | \??\.([A-Za-z_$][\w$-]*)(?!\s*\() )""", re.X)


def access(source: str) -> tuple[str | int, ...] | None:
    """.a.b["c d"][0] -> its keys, or None if there is something different."""
    found: list[str | int] = []
    at = 0
    while at < len(source.rstrip()):
        if (match := ACCESS.match(source, at)) is None:
            return None
        found.append(int(match[3]) if match[3] else next(item for item in (match[1], match[2], match[4]) if item is not None))
        at = match.end()
    return tuple(found)


def dotted(source: str) -> tuple[str | int, ...] | None:
    """a.b[0]["c"] -> its keys."""
    return access("." + source.strip()) if source.strip() else None


def template(source: str, resolve: Resolve, start: str = "{{", end: str = "}}") -> Value:
    """A text with expressions between two signs."""
    found: list[str | Ref | Unknown | Either] = []
    at = 0
    while (left := source.find(start, at)) >= 0:
        right = closing(source, left + len(start), end)
        if right < 0:
            break
        found += [source[at:left], *_keep(resolve(source[left + len(start):right].strip()))]
        at = right + len(end)
    return text(*found, source[at:])


def closing(source: str, at: int, end: str) -> int:
    """The place of the end sign that is not in a text of the expression."""
    sign = ""
    while at < len(source):
        if sign:
            if source[at] == "\\":
                at += 1
            elif source[at] == sign:
                sign = ""
        elif source.startswith(end, at):
            return at
        elif source[at] in "\"'`" and source.find(source[at], at + 1) > 0:
            sign = source[at]
        at += 1
    return -1


def _keep(value: Value) -> tuple[str | Ref | Unknown | Either, ...]:
    return parts(json.dumps(value) if isinstance(value, (bool, list, dict)) else value)


def literal(source: str) -> Any:
    """The value of a number, a text, true, false, or null. ... if it is something different."""
    source = source.strip()
    if match := re.fullmatch(r"""'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"|`((?:[^`\\$]|\\.)*)`""", source, re.S):
        raw = next(item for item in match.groups() if item is not None)
        return re.sub(r"\\(.)", lambda sign: {"n": "\n", "t": "\t"}.get(sign[1], sign[1]), raw, flags=re.S)
    if re.fullmatch(r"-?\d+", source):
        return int(source)
    if re.fullmatch(r"-?\d+\.\d+", source):
        return float(source)
    return {"true": True, "false": False, "null": None, "undefined": None}.get(source, ...)


def divide(source: str, sign: str) -> list[str]:
    """The parts between a sign that is not in a text or in brackets."""
    found, depth, quote, start, at = [], 0, "", 0, 0
    while at < len(source):
        character = source[at]
        if quote:
            if character == "\\":
                at += 1
            elif character == quote:
                quote = ""
        elif character in "\"'`":
            quote = character
        elif character in "([{":
            depth += 1
        elif character in ")]}":
            depth -= 1
        elif depth == 0 and source.startswith(sign, at):
            found.append(source[start:at])
            start = at = at + len(sign)
            continue
        at += 1
    return [*found, source[start:]]


def joined(source: str, resolve: Resolve, sign: str = "+") -> Value | None:
    """'a' + b + 'c' as a text. None if this is no such expression. A sum of numbers is not one."""
    items = divide(source, sign)
    if len(items) < 2:
        return None
    known = [literal(item) for item in items]
    if not any(isinstance(item, str) for item in known):
        return None
    return text(*(part for item, value in zip(items, known) for part in parts(resolve(item.strip()) if value is ... else value)))


def either(source: str, resolve: Resolve) -> Value | None:
    """a || b || 'c'. None if this is no such expression."""
    items = divide(source, "||")
    if len(items) < 2 or divide(source, "&&")[1:]:
        return None
    return Either(tuple(resolve(item.strip()) if (value := literal(item)) is ... else value for item in items))


def json_value(found: Value, source: str) -> Value:
    """The JSON tree of a text that has expressions in it, such as {"id": {{a}}, "name": "{{b}}"}."""
    marks = [part for part in parts(found) if not isinstance(part, str)]
    if len(marks) == 1 and parts(found) == (marks[0],):
        return marks[0]
    number = iter(range(len(marks)))
    plain = "".join(part if isinstance(part, str) else f"\ue000{next(number)}\ue001" for part in parts(found))
    try:
        return _fill(json.loads(re.sub(r"(?<=[:,\[])(\s*)(\ue000\d+\ue001)(\s*)(?=[,}\]])", '\\1"\ue002\\2"\\3', plain)), marks)  # type: ignore[no-any-return]
    except ValueError:
        return Unknown(source)


def _fill(tree: Any, marks: list[Any]) -> Any:
    if isinstance(tree, str):
        if tree.startswith("\ue002"):  # a complete value: JSON.stringify(x) has no quotes around it, thus it is x
            found = marks[int(tree[2:-1])]
            return Ref(found.sources, found.path) if isinstance(found, Ref) else found
        return text(*(marks[int(piece)] if number % 2 else piece for number, piece in enumerate(re.split("\ue000(\\d+)\ue001", tree))))
    if isinstance(tree, dict):
        return {key: _fill(value, marks) for key, value in tree.items()}
    return [_fill(value, marks) for value in tree] if isinstance(tree, list) else tree


# Comparisons

SIGNS = re.compile(r"\s*(&&|\|\||==|!=|=~|!~|>=|<=|>|<|!|\(|\)|,)")


def comparison(source: str, resolve: Resolve, words: Callable[[str, list[str]], Condition | None] = lambda name, args: None) -> Condition:
    """a == 'b' && (c != d || !e). words: the known functions of the language, such as contains(a, b)."""
    source = source.strip()
    if len(found := divide(source, "||")) > 1:
        return Logic("or", tuple(comparison(part, resolve, words) for part in found))
    if len(found := divide(source, "&&")) > 1:
        return Logic("and", tuple(comparison(part, resolve, words) for part in found))
    if source.startswith("!") and not source.startswith("!="):
        return Logic("not", (comparison(source[1:], resolve, words),))
    if source.startswith("(") and closing(source, 1, ")") == len(source) - 1:
        return comparison(source[1:-1], resolve, words)
    operators: list[tuple[str, Operator]] = [("==", "=="), ("!=", "!="), ("=~", "matches"), (">=", ">="), ("<=", "<="), (">", ">"), ("<", "<")]
    for sign, op in operators:
        if len(found := divide(source, sign)) == 2:
            left, right = (resolve(part.strip()) if (value := literal(part)) is ... else value for part in found)
            if op == "matches" and isinstance(right, Unknown) and (match := re.fullmatch(r"/(.*)/", found[1].strip())):
                right = match[1]
            return Test("exists", left) if op == "!=" and right is None else Logic("not", (Test("exists", left),)) if op == "==" and right is None else Test(op, left, right)
    if match := re.fullmatch(r"([A-Za-z_][\w.]*)\((.*)\)", source, re.S):
        return result if (result := words(match[1], [part.strip() for part in divide(match[2], ",") if part.strip()])) is not None else Unknown(source)
    if isinstance(value := literal(source), bool):
        return value
    found_value = resolve(source)
    return found_value if isinstance(found_value, Unknown) else Test("true", found_value)


def unknowns(value: Any) -> bool:
    from .ir import walk

    return any(isinstance(item, Unknown) for item in walk(value))


__all__ = ["Resolve", "Text", "access", "comparison", "divide", "dotted", "either", "joined", "json_value", "literal", "template", "unknowns"]
