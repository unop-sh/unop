"""Routes: V01_CONTRACT.md section 3.10, rules 1 and 5. A route selects a later step, or several parallel branches, from the output of a step.

A branch starts at a target of the route. Only a route selects its next step. Without a route that matches, the branch goes to its join.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, NamedTuple, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import Json

END = "end"
CONDITIONS = {"equals", "in_", "gt", "lt", "exists"}


class RouteTable(BaseModel):
    """One [[routes]] table."""

    model_config = ConfigDict(extra="forbid", strict=True)

    from_: str = Field(alias="from", description="Step that produced the output.")
    field: str | None = Field(None, description="Dotted path in the output, such as ticket.severity.")
    equals: Any = Field(None, description="Match if the value is equal.")
    in_: list[Any] | None = Field(None, alias="in", description="Match if the value is in the list.")
    gt: int | float | str | None = Field(None, description="Match if the value is greater.")
    lt: int | float | str | None = Field(None, description="Match if the value is less.")
    exists: bool | None = Field(None, description="Match if the field is present (true) or absent (false).")
    to: str | list[str] = Field(description="A later step, or end. A list starts one parallel branch for each step.")
    join: Literal["all", "any"] = Field("all", description="For a list: wait for all branches, or for the first branch that succeeds.")
    join_to: str | None = Field(None, description="For a list: the step after the branches, or end. Default: the step after the last step of the branches.")

    @model_validator(mode="after")
    def _one_condition(self) -> Self:
        conditions = self.model_fields_set & CONDITIONS
        if len(conditions) > 1:
            raise ValueError("a route has at most one of equals, in, gt, lt, exists")
        if bool(conditions) != (self.field is not None):
            raise ValueError("a condition needs field, and field needs a condition")
        if isinstance(self.to, str) and self.model_fields_set & {"join", "join_to"}:
            raise ValueError("join and join_to need a list in to")
        if isinstance(self.to, list) and (not self.to or len(set(self.to)) != len(self.to)):
            raise ValueError("a list in to needs one or more different steps")
        return self

    def table(self) -> dict[str, Any]:
        """The keys that have an effect."""
        return self.model_dump(by_alias=True, exclude_none=True, exclude={"join"} if isinstance(self.to, str) else None)


class Edge(NamedTuple):
    """One possible change from a step to a step, or to END."""

    source: str
    target: str
    route: int | None  # the index of the route. None: no route matches
    join: str | None = None  # all or any, if the change is the end of a branch


def _targets(route: RouteTable) -> list[str]:
    return [route.to] if isinstance(route.to, str) else route.to


def members(routes: Sequence[RouteTable], start: str, stop: str | None = None) -> set[str]:
    """All steps that a branch can reach from its first step, without the step of its join."""
    found: set[str] = set()
    todo = [start]
    while todo:
        if (name := todo.pop()) not in found and name not in (END, stop):
            found.add(name)
            todo += [next for route in routes if route.from_ == name for next in (*_targets(route), route.join_to or END)]
    return found


def join(routes: Sequence[RouteTable], route: RouteTable, steps: Sequence[str]) -> str:
    """The step after the branches of a route that is not in a branch, or END."""
    if route.join_to:
        return route.join_to
    last = max((steps.index(name) for target in route.to for name in members(routes, target) if name in steps), default=steps.index(route.from_))
    return steps[last + 1] if last + 1 < len(steps) else END


def edges(routes: Sequence[RouteTable], steps: Sequence[str]) -> list[Edge]:
    """All changes that the routes and the order of the steps permit. The routes have no problems()."""
    found: dict[Edge, None] = {}
    todo: list[tuple[str, str | None, str | None]] = [(steps[0], None, None)] if steps else []  # a step, and for a branch its next step and its join
    seen = set(todo)

    def go(step: str, target: str, route: int | None, exit: str | None, how: str | None) -> None:
        end = exit is not None and target in (END, exit)
        found[Edge(step, str(exit) if end else target, route, how if end else None)] = None
        visit(target, exit, how)

    def visit(step: str, exit: str | None, how: str | None) -> None:
        if step in steps and step != exit and (step, exit, how) not in seen:
            seen.add((step, exit, how))
            todo.append((step, exit, how))

    while todo:
        step, exit, how = todo.pop(0)
        for index, route in enumerate(routes):
            if route.from_ != step:
                continue
            if isinstance(route.to, str):
                go(step, route.to, index, exit, how)
            else:
                after = route.join_to or exit or join(routes, route, steps)
                after = exit if exit and after == END else after
                for target in route.to:
                    go(step, target, index, after, route.join)
                visit(after, exit, how)
            if route.field is None:
                break
        else:
            go(step, exit or next(iter(steps[steps.index(step) + 1:]), END), None, exit, how)
    return sorted(found, key=lambda edge: steps.index(edge.source))


def problems(routes: Sequence[RouteTable], steps: Sequence[str]) -> list[str]:
    found = [f"route from {route.from_}: no step {name}" for route in routes
             for name in dict.fromkeys((route.from_, *_targets(route), route.join_to or END)) if name not in steps and (name != END or name == route.from_)]
    found += [f"route from {route.from_} to {name}: the target must be a later step" for route in routes for name in (*_targets(route), route.join_to or END)
              if route.from_ in steps and name in steps and steps.index(name) <= steps.index(route.from_)]
    for route in routes if not found else ():  # each route goes forward, thus there is no cycle
        if isinstance(route.to, str):
            continue
        where = f"route from {route.from_} to {', '.join(route.to)}"
        if route.join == "any" and END in route.to:
            found.append(f"{where}: a branch to {END} has no step, thus it cannot be the first branch that succeeds")
        branches = [members(routes, target, route.join_to) for target in route.to]
        twice = [name for name in steps if sum(name in branch for branch in branches) > 1]
        if twice:
            found.append(f"{where}: step {twice[0]} is in two branches")
        if route.join_to in steps and any(steps.index(name) > steps.index(str(route.join_to)) for branch in branches for name in branch):
            found.append(f"{where}: join_to {route.join_to} must come after each step of the branches")
    if routes and END in steps:
        found.append(f"a workflow with routes cannot have a step with the name {END}")
    return found


def _same(left: Any, right: Any) -> bool:
    """JSON equality. Python has True == 1; JSON does not."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same, left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    return bool(left == right)


def _comparable(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    return isinstance(left, (int, float)) and isinstance(right, (int, float)) or isinstance(left, str) and isinstance(right, str)


def _matches(route: RouteTable, output: Json) -> bool:
    if route.field is None:
        return True
    value: Any = output
    present = True
    for name in route.field.split("."):
        present = present and isinstance(value, Mapping) and name in value
        value = value[name] if present else None
    if route.exists is not None:
        return present is route.exists
    if not present:
        return False
    if route.in_ is not None:
        return any(_same(value, item) for item in route.in_)
    if route.gt is not None:
        return _comparable(value, route.gt) and bool(value > route.gt)
    if route.lt is not None:
        return _comparable(value, route.lt) and bool(value < route.lt)
    return _same(value, route.equals)


def match(routes: Sequence[RouteTable], step: str, output: Json) -> RouteTable | None:
    """The first route that matches the output."""
    return next((route for route in routes if route.from_ == step and _matches(route, output)), None)


def next_step(routes: Sequence[RouteTable], step: str, output: Json, steps: Sequence[str], exit: str | None = None) -> str | None:
    """Return the next step, or None at the end. After a list in to, it is the step after the join.

    Without a matching route, the definition order applies. In a branch, exit is its join, and None is the end of the branch.
    """
    route = match(routes, step, output)
    if route is None:
        name = exit or next(iter(steps[steps.index(step) + 1:]), END)
    elif isinstance(route.to, str):
        name = route.to
    else:
        name = route.join_to or exit or join(routes, route, steps)
    return None if name in (END, exit) else name


def text(route: Mapping[str, Any]) -> str:
    """One line for a person. A list has a + between its parallel branches."""
    return " ".join(f"{key}={'+'.join(value) if key == 'to' and isinstance(value, list) else value}" for key, value in route.items())
