"""The graph of a workflow: its steps, the approval gates, and the parallel branches. It reads 'unop check --json' and the syntax tree. It never executes the workflow."""

import ast
import json
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from unop.hooks import CLI
from unop.routes import END, RouteTable, edges
from unop.term import MARKS, WORDS

from .protocols import safe
from .screen import Cell, cells, fit

type Text = tuple[str, str]  # one line of a box, and its tone
type Function = ast.FunctionDef | ast.AsyncFunctionDef
PARALLEL = {"gather", "wait", "as_completed", "create_task"}
SPACE = 3  # columns between two boxes
UP, DOWN, LEFT, RIGHT = 1, 2, 4, 8
LINES = {3: "│", 12: "─", 5: "╯", 9: "╰", 6: "╮", 10: "╭", 7: "┤", 11: "├", 13: "┴", 14: "┬", 15: "┼", 1: "│", 2: "│", 4: "─", 8: "─"}


class GraphError(Exception):
    """The workflow has no graph. The text says why."""


@dataclass(frozen=True)
class Node:
    title: str
    lines: Sequence[Text] = ()
    tone: str = ""


@dataclass
class Graph:
    name: str
    nodes: dict[str, Node]
    edges: list[tuple[str, str]]
    notes: list[str] = field(default_factory=list)
    problems: int = 0


@dataclass
class Box:
    """Cells. A box without a node keeps a column free for a line that goes past a layer."""

    x: int
    y: int
    width: int
    height: int
    node: Node | None

    @property
    def center(self) -> int:
        return self.x + self.width // 2


@dataclass
class Layout:
    width: int
    height: int
    boxes: list[Box]
    lines: list[tuple[int, int, int, int]]  # x1, y1, x2, y2: horizontal or vertical
    arrows: list[tuple[int, int]]


def _name(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _decorated(function: Function, word: str) -> ast.expr | None:
    return next((item for item in function.decorator_list if getattr(item.func if isinstance(item, ast.Call) else item, "attr", "") == word), None)


class _Main:
    """The order of the steps in @wf.main. shortcut: it does not follow a call to a helper function."""

    def __init__(self, steps: Mapping[str, str]) -> None:
        self.steps = steps
        self.edges: dict[tuple[str, str], None] = {}

    def many(self, nodes: Iterable[ast.AST], ends: set[str]) -> set[str]:
        for node in nodes:
            ends = self.one(node, ends)
        return ends

    def one(self, node: ast.AST, ends: set[str]) -> set[str]:
        match node:
            case ast.If():
                ends = self.one(node.test, ends)
                return self.many(node.body, ends) | self.many(node.orelse, ends)
            case ast.IfExp():
                ends = self.one(node.test, ends)
                return self.one(node.body, ends) | self.one(node.orelse, ends)
            case ast.Match():
                ends = self.one(node.subject, ends)
                return ends.union(*(self.many(case.body, ends) for case in node.cases))
            case ast.For() | ast.AsyncFor() | ast.While():
                ends = self.one(node.test if isinstance(node, ast.While) else node.iter, ends)
                return self.many(node.orelse, ends | self.many(node.body, ends))
            case ast.Try() | ast.TryStar():
                done = self.many(node.body, ends)
                failed = [self.many(handler.body, ends | done) for handler in node.handlers]
                return self.many(node.finalbody, self.many(node.orelse, done).union(*failed))
            case ast.Return():
                for end in self.one(node.value, ends) if node.value else ends:
                    self.edges[end, END] = None
                return set()
            case ast.Raise():
                self.many(ast.iter_child_nodes(node), ends)
                return set()
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef() | ast.Lambda():
                return ends
            case ast.Call() if getattr(node.func, "attr", getattr(node.func, "id", "")) in PARALLEL and node.args:
                return set().union(*(self.one(item, ends) for item in node.args))
        ends = self.many(ast.iter_child_nodes(node), ends)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in self.steps:
            step = self.steps[node.func.id]
            self.edges |= dict.fromkeys((end, step) for end in ends)
            return {step}
        return ends


def _reached(function: Function, table: Mapping[str, Function], steps: Mapping[str, str], seen: set[str]) -> set[str]:
    """This function and the helper functions that it names."""
    seen.add(function.name)
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id in table and node.id not in seen and node.id not in steps:
            _reached(table[node.id], table, steps, seen)
    return seen


def _target(row: Mapping[str, Any]) -> str:
    parts = urlsplit(row["target"])
    return f"{row['connection']}{parts.path}" if parts.scheme in ("http", "https") else str(row["target"])


def _condition(route: RouteTable) -> str:
    word = next(iter(route.model_fields_set & {"equals", "in_", "gt", "lt", "exists"}))
    sign = {"equals": "=", "in_": "in", "gt": ">", "lt": "<", "exists": "exists ="}[word]
    to = route.to if isinstance(route.to, str) else ", ".join(route.to)
    return f"{route.field} {sign} {json.dumps(getattr(route, word), ensure_ascii=False)}: {to}"


def build(plan: Mapping[str, Any], source: str) -> Graph:
    """plan: the output of 'unop check --json'. source: the text of the workflow."""
    table = {node.name: node for node in ast.walk(ast.parse(source)) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    steps = {name: step for name, function in table.items() if isinstance(call := _decorated(function, "step"), ast.Call) and call.args
             and (step := _name(call.args[0])) is not None}
    routes = [RouteTable.model_validate(route) for route in plan["routes"]]
    order = [step for step in plan["steps"] if isinstance(step, str)]
    main = next((function for function in table.values() if _decorated(function, "main")), None)
    joins: dict[str, str | None] = {}
    notes = []
    if main:
        flow = _Main(steps)
        flow.edges |= dict.fromkeys((end, END) for end in flow.many(main.body, set()))
        links = list(flow.edges)
        notes.append("The code of @wf.main selects the order.")
    else:
        found = edges(routes, order)
        joins = {edge.target: edge.join for edge in found if edge.join}
        links = list(dict.fromkeys((edge.source, edge.target) for edge in found))
    nodes: dict[str, Node] = {}
    for name, step in steps.items():
        reached = _reached(table[name], table, steps, set())
        lines: list[Text] = [(f"after {'the first branch' if joins[step] == 'any' else 'all branches'}", "dim")] if step in joins else []
        calls = [node for item in reached for node in ast.walk(table[item]) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
        if any(isinstance(call.func, ast.Attribute) and call.func.attr == "run" and getattr(call.func.value, "attr", "") == "agent" for call in calls):
            lines.append(("AI agent", ""))
        lines += [("ASK a person", "warn") for row in plan["approvals"] if row["in"] in reached]
        for row in plan["requests"]:
            if row["in"] in reached:
                lines.append((f"{row['gate'].upper()} {row['op']} {_target(row)}", WORDS.get(row["gate"].upper(), "warn")))
                if row["undo"] or row["irreversible"]:
                    lines.append((f"undo: {row['undo']}" if row["undo"] else "no undo", "dim"))
        lines += [(_condition(route), "dim") for route in routes if route.from_ == step and route.field]
        nodes[step] = Node(safe(step), [(safe(text), tone) for text, tone in lines], "warn" if any(tone == "warn" for _, tone in lines) else "")
    links = [(start, end) for start, end in links if start in nodes and (end in nodes or end == END)]
    if any(end == END for _, end in links):
        nodes.setdefault(END, Node(END, [("after the first branch" if joins[END] == "any" else "after all branches", "dim")] if END in joins else [], "dim"))
    if hidden := len(plan["subflows"]):
        notes.append(f"{hidden} subflow{'s' if hidden > 1 else ''} not shown: {', '.join(plan['subflows'])}")
    return Graph(safe(plan["workflow"]), nodes, links, [safe(note) for note in notes], len(plan["problems"]))


def read(path: Path) -> Graph:
    path = path.resolve()
    done = subprocess.run([*CLI, "check", str(path), "--json"], capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    try:
        return build(json.loads(done.stdout), path.read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError):  # 'unop check' says why
        raise GraphError(safe(next(iter(done.stderr.strip().splitlines()), f"{path} has no plan")).removeprefix("unop: ")) from None


def live(graph: Graph, events: Sequence[Mapping[str, Any]]) -> Graph:
    """The graph with the last state of each step in a run."""
    states = {event["step"]: event["type"].partition(".")[2] for event in events if event.get("step") and str(event["type"]).startswith("attempt.")}
    return replace(graph, nodes={name: replace(node, tone=(tone := MARKS.get(states[name], ("", ""))[1]), lines=[(safe(states[name]), tone), *node.lines])
                                 if name in states else node for name, node in graph.nodes.items()})


def _layers(graph: Graph) -> tuple[list[list[str]], list[list[tuple[str, str]]], int]:
    """Each step in a layer below all steps before it, the edges between two layers, and the number of edges that go back."""
    number = {name: index for index, name in enumerate(_order(graph))}
    links = [(start, end) for start, end in graph.edges if number[start] < number[end]]
    layer = dict.fromkeys(number, 0)
    for name in number:
        layer[name] = max((layer[start] + 1 for start, end in links if end == name), default=0)
    rows: list[list[str]] = [[] for _ in range(max(layer.values(), default=-1) + 1)]
    for name in number:
        rows[layer[name]].append(name)
    gaps: list[list[tuple[str, str]]] = [[] for _ in rows]
    for index, (start, end) in enumerate(links):
        for level in range(layer[start], layer[end]):  # an empty box in each layer between the two
            below = end if level + 1 == layer[end] else f"\0{index}.{level}"
            if below != end:
                rows[level + 1].append(below)
            gaps[level].append((start, below))
            start = below
    return rows, gaps, len(graph.edges) - len(links)


def _order(graph: Graph) -> list[str]:
    """The steps in the order of the flow, not of the file: depth first, last step first. A cycle does not stop it."""
    done: dict[str, None] = {}
    seen: set[str] = set()
    after = {name: [end for start, end in graph.edges if start == name] for name in graph.nodes}
    targets = {end for _, end in graph.edges}
    for root in sorted(reversed(graph.nodes), key=lambda name: name not in targets):  # a step without a step before it is last here, thus first in the result
        stack = [(root, iter(reversed(after[root])))] if root not in seen else []
        seen.add(root)
        while stack:
            name, rest = stack[-1]
            if (following := next(rest, None)) is None:
                done[name] = None
                stack.pop()
            elif following not in seen:
                seen.add(following)
                stack.append((following, iter(reversed(after[following]))))
    return list(reversed(done))


def layout(graph: Graph, columns: int) -> Layout:
    """columns: the width that the graph should have. Many parallel branches can need more."""
    rows, gaps, _ = _layers(graph)
    boxes: dict[str, Box] = {}
    lines, arrows = [], []
    for level, row in enumerate(rows):
        room = max(16, (columns - SPACE * (len(row) - 1)) // max(1, len(row)))
        for name in row:
            node = graph.nodes.get(name)
            size = max(len(cells(text)) for text in (node.title, *(text for text, _ in node.lines))) + 4 if node else 1
            enter = sum(end == name for _, end in gaps[level - 1]) if level else 0
            boxes[name] = Box(0, 0, max(min(size, room), 2 * enter + 3 if node else 1), 3 + len(node.lines) if node else 0, node)
    total = max((sum(boxes[name].width + SPACE for name in row) - SPACE for row in rows), default=0)
    for row in rows:
        x = total // 2 - (sum(boxes[name].width + SPACE for name in row) - SPACE) // 2
        for name in row:
            boxes[name].x = x
            x += boxes[name].width + SPACE
    y = 0
    for row, gap in zip(rows, gaps):
        height = max(boxes[name].height for name in row)
        for name in row:
            boxes[name].y, boxes[name].height = y, boxes[name].height or height
        y += height
        if not gap:
            continue
        tracks = _tracks(row, gap, boxes)
        flat = sum(exits != entries for exits, entries in tracks)
        bottom, level = y + flat + 1, y
        for exits, entries in tracks:
            level += exits != entries
            lines += [(x, y, x, level) for x in exits] + [(x, level, x, bottom) for x in entries]
            if exits != entries:
                lines.append((min(exits + entries), level, max(exits + entries), level))
        # a line starts at its box, also if a different box of the layer is higher
        lines += [(boxes[name].center, boxes[name].y + boxes[name].height, boxes[name].center, y) for name in row
                  if boxes[name].y + boxes[name].height < y and any(start == name for start, _ in gap)]
        ends = [boxes[end] for _, end in gap if boxes[end].node]
        arrows += [(x, bottom) for x in dict.fromkeys(x for _, entries in tracks for x in entries) if any(box.x <= x < box.x + box.width for box in ends)]
        y = bottom + 1
    lines += [(box.center, box.y, box.center, box.y + box.height) for box in boxes.values() if box.node is None]
    return Layout(total, y, [box for box in boxes.values() if box.node], lines, arrows)


def _tracks(row: Sequence[str], gap: Sequence[tuple[str, str]], boxes: Mapping[str, Box]) -> list[tuple[list[int], list[int]]]:
    """The columns where each line leaves the boxes, and where it enters the next ones, from the top line to the last one.

    Steps with the same steps after them have one line. Two lines never use the same column at the same height: that would show an edge that does not exist.
    shortcut: lines that go past a layer and block each other in a circle can still touch. No graph of the test has this. Then: a real router.
    """
    shared: dict[tuple[str, ...], list[str]] = {}
    for start in row:
        if ends := tuple(end for first, end in gap if first == start):
            shared.setdefault(ends, []).append(start)
    used: dict[str, int] = {}
    todo = []
    # a line from one box to one box is first: it can be straight
    for ends, starts in sorted(shared.items(), key=lambda item: len(item[0]) + len(item[1]) > 2 or boxes[item[1][0]].center != boxes[item[0][0]].center):
        entries = []
        for end in ends:
            count = used[end] = used.get(end, -1) + 1
            entries.append(boxes[end].center + (count + 1) // 2 * (-2 if count % 2 else 2))
        todo.append(([boxes[start].center for start in starts], entries))
    empty = {boxes[end].center for _, end in gap if boxes[end].node is None}  # a line must meet these at the center
    found = []
    while todo:
        free = next((track for track in todo if not any(set(other[0]) & set(track[1]) for other in todo if other is not track)), None)
        if free is None:  # two lines change places: one enters beside its column
            free = next((track for track in todo if not set(track[1]) & empty), todo[0])
            free[1][:] = [x + 1 for x in free[1]] if not set(free[1]) & empty else free[1]
        todo.remove(free)
        found.append(free)
    return found


def captions(graph: Graph) -> list[str]:
    back = _layers(graph)[2]
    return [*graph.notes, *(["A step can run again. The graph does not show this."] if back else [])]


def draw(graph: Graph, columns: int) -> list[list[Cell]]:
    """The graph as text."""
    found = layout(graph, columns)
    grid = [[Cell(" ")] * found.width for _ in range(found.height)]
    masks: dict[tuple[int, int], int] = {}
    for x1, y1, x2, y2 in found.lines:
        for x in range(x1, x2 + 1):
            for y in range(y1, y2 + 1):
                masks[x, y] = masks.get((x, y), 0) | (LEFT * (x > x1) | RIGHT * (x < x2) | UP * (y > y1) | DOWN * (y < y2))
    for (x, y), mask in masks.items():
        grid[y][x] = Cell(LINES.get(mask, "│"), "dim")
    for x, y in found.arrows:
        grid[y][x] = Cell("▼", "dim")
    for box in found.boxes:
        assert box.node
        tone, inside = box.node.tone, box.width - 4
        rows = [fit(cells(box.node.title, "bold"), inside), *(fit(cells(text, color), inside) for text, color in box.node.lines)]
        grid[box.y][box.x:box.x + box.width] = cells("╭" + "─" * (box.width - 2) + "╮", tone)
        for index, row in enumerate(rows, box.y + 1):
            grid[index][box.x:box.x + box.width] = [Cell("│", tone), Cell(" "), *row, Cell(" "), Cell("│", tone)]
        grid[box.y + box.height - 1][box.x:box.x + box.width] = cells("╰" + "─" * (box.width - 2) + "╯", tone)
    return grid
