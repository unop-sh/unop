"""Put the steps of a graph into the order of unop: one step after the other, and [[routes]] for each branch.

If the branches of a graph mix in a way that routes cannot show, each step looks itself if one of the steps before it selected it.
"""

from dataclasses import dataclass, field
from typing import Any

from unop.routes import END, RouteTable, problems

from .ir import VARS, Edge, Manual, Ref, Step, Test, WorkflowIR, identifier, unique


@dataclass
class Layout:
    steps: list[Step]
    routes: list[dict[str, Any]] = field(default_factory=list)
    before: dict[str, list[tuple[str, str | None]]] | None = None  # not None: each step looks itself


def arrange(flow: WorkflowIR) -> Layout:
    first = _entries(flow)
    table = {step.id: step for step in flow.steps}
    order = _order(first, table, flow)
    for step in flow.steps:
        if step.id not in order:
            flow.manual_items.append(Manual(step.label, "Nothing leads to this item, thus it never runs. It is not in the workflow", step.type))
            for node in flow.nodes:
                if node.detail == f"step {step.id}":
                    node.result, node.detail = "manual", "nothing leads to this item, thus it never runs"
    flow.steps = [table[name] for name in order]
    for step in flow.steps:
        step.next = [edge for edge in step.next if edge.target in order]
    routes = _routes(flow.steps)
    if routes is not None and not problems([RouteTable.model_validate(route) for route in routes], order):
        return Layout(flow.steps, routes)
    before: dict[str, list[tuple[str, str | None]]] = {name: [] for name in order}
    for step in flow.steps:
        for edge in step.next:
            before[edge.target].append((step.id, edge.case))
    return Layout(flow.steps, before=before)


def _entries(flow: WorkflowIR) -> list[str]:
    """The first steps. Several triggers with different first steps get a step that selects one of them."""
    known = {step.id for step in flow.steps}
    starts = [(trigger, [name for name in dict.fromkeys(trigger.first) if name in known]) for trigger in flow.triggers]
    starts = [(trigger, first) for trigger, first in starts if first]
    if not starts:
        targets = {edge.target for step in flow.steps for edge in step.next}
        first = [step.id for step in flow.steps if step.id not in targets] or [step.id for step in flow.steps[:1]]
        if len(first) < 2:
            return first
        flow.steps.insert(0, Step("begin", "Begin", "join", "unop", [Edge(name) for name in first]))
        return ["begin"]
    if len({tuple(first) for _, first in starts}) == 1 and len(starts[0][1]) == 1:
        return starts[0][1]
    if len({tuple(first) for _, first in starts}) == 1:
        flow.steps.insert(0, Step("begin", "Begin", "join", "unop", [Edge(name) for name in starts[0][1]]))
        return ["begin"]
    names: set[str] = set()
    step = Step("begin", "Begin: select the trigger", "choose", "unop", note="Several triggers start this workflow. The variable begin selects one: unop run workflow.py --var begin=NAME")
    for trigger, first in starts:
        case = unique(identifier(trigger.label, "trigger"), names)
        step.cases.append((case, Test("==", Ref((VARS,), ("begin",)), case)))
        step.next += [Edge(name, case) for name in first]
    flow.vars["begin"] = step.cases[0][0]
    flow.steps.insert(0, step)
    return ["begin"]


def _order(first: list[str], table: dict[str, Step], flow: WorkflowIR) -> list[str]:
    """Each step after all steps that lead to it, with the steps of one branch together. A way back is removed and is in the report."""
    state: dict[str, int] = {}
    order: list[str] = []
    # A stack and not a recursion: a long workflow has more steps than Python has frames
    for start in reversed(first):
        stack = [(start, iter(list(reversed(table[start].next))))] if start not in state else []
        state.setdefault(start, 1)
        while stack:
            name, edges = stack[-1]
            edge = next(edges, None)
            if edge is None:
                stack.pop()
                state[name] = 2
                order.append(name)
            elif edge.target not in table or state.get(edge.target) == 1:
                table[name].next.remove(edge)
                if edge.target in table:
                    flow.manual_items.append(Manual(table[name].label, f"The source goes back from here to {table[edge.target].label!r}. unop goes only forward: write this as a loop in one step"))
            elif edge.target not in state:
                state[edge.target] = 1
                stack.append((edge.target, iter(list(reversed(table[edge.target].next)))))
    return order[::-1]


def _reach(start: str, stop: str, table: dict[str, Step]) -> set[str]:
    found: set[str] = set()
    todo = [start]
    while todo:
        if (name := todo.pop()) not in found and name not in (END, stop):
            found.add(name)
            todo += [edge.target for edge in table[name].next]
    return found


def _after(steps: list[Step]) -> dict[str, set[str]]:
    """For each step, the steps that come after it on each way to the end."""
    found: dict[str, set[str]] = {END: {END}}
    for step in reversed(steps):
        ways = [found[edge.target] for edge in step.next]
        open_case = step.kind == "choose" and any(all(edge.case != case for edge in step.next) for case, _ in step.cases) or step.kind == "approve"
        found[step.id] = {step.id} | (set.intersection(*ways, *([found[END]] if open_case else [])) if ways else {END})
    return found


def _routes(steps: list[Step]) -> list[dict[str, Any]] | None:
    """The [[routes]] for this order, or None if two parallel branches share a step."""
    table, after, place = {step.id: step for step in steps}, _after(steps), {step.id: index for index, step in enumerate(steps)}
    place[END] = len(steps)
    inside: set[str] = set()  # the steps of a parallel branch: without a route, they go to the join
    routes: list[dict[str, Any]] = []
    for step in steps:
        cases: list[str | None] = [case for case, _ in step.cases] if step.kind in ("choose", "approve") else [None]
        for case in cases:
            targets = list(dict.fromkeys(edge.target for edge in step.next if edge.case == case))
            head: dict[str, Any] = {"from": step.id} | ({} if case is None else {"field": "case", "equals": case})
            if len(targets) > 1:
                join = min(set.intersection(*(after[name] for name in targets)), key=place.__getitem__)
                branches = [name for name in targets if name != join]
                members = [_reach(name, join, table) for name in branches]
                if sum(map(len, members)) > len(set().union(*members)):
                    return None
                if len(branches) > 1:
                    inside |= set().union(*members)
                    routes.append(head | {"to": branches, "join_to": join})
                    continue
                targets = branches
            following = steps[place[step.id] + 1].id if place[step.id] + 1 < len(steps) else END
            target = targets[0] if targets else END
            if case is not None or step.id not in inside and target != following or step.id in inside and targets:
                routes.append(head | {"to": target})
    return routes


def ran_before(layout: Layout, target: str, sources: tuple[str, ...]) -> bool:
    """True if one of these steps always ran before the target. After a join, all parallel branches ran. After a choice, only one."""
    table = {step.id: step for step in layout.steps}
    parallel: dict[str, set[str]] = {}  # a join -> the steps of the parallel branches before it
    for route in layout.routes:
        if isinstance(route["to"], list) and route["join_to"] != END:
            branches = [_reach(name, route["join_to"], table) for name in route["to"]]
            parallel.setdefault(route["join_to"], set()).update(*branches)
    missing: dict[str, bool] = {}  # True: the step can start before a source ran
    entry = layout.steps[0].id if layout.steps else ""
    before: dict[str, list[str]] = {step.id: [] for step in layout.steps}
    for step in layout.steps:
        for edge in step.next:
            before[edge.target].append(step.id)
    for step in layout.steps:
        def own(name: str) -> bool:
            return missing[name] and name not in sources

        ways = [own(name) for name in before[step.id] if name not in parallel.get(step.id, set())]
        for route in layout.routes:
            if isinstance(route["to"], list) and route["join_to"] == step.id:
                found = []
                for name in route["to"]:
                    inside = _reach(name, step.id, table)
                    last = [item for item in inside if any(edge.target == step.id for edge in table[item].next) or _open_end(table[item])]
                    found.append(any(own(item) for item in last))
                ways.append(all(found) and own(route["from"]))
        missing[step.id] = step.id == entry or any(ways) or not before[step.id]
        if step.id == target:
            return not missing[target]
    return False


def _open_end(step: Step) -> bool:
    return not step.next or bool(step.cases) and any(all(edge.case != case for edge in step.next) for case, _ in step.cases)


__all__ = ["Layout", "arrange", "ran_before"]
