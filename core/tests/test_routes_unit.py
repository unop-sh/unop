from typing import Any

import pytest
from pydantic import ValidationError
from unop.routes import RouteTable, next_step, problems

STEPS = ["a", "b", "c"]


def route(**table: Any) -> RouteTable:
    return RouteTable.model_validate({"from": "a", "to": "c"} | table)


@pytest.mark.parametrize("condition, output, taken", [
    ({}, None, True),
    ({"field": "x.y", "equals": "hi"}, {"x": {"y": "hi"}}, True),
    ({"field": "x.y", "equals": "hi"}, {"x": "hi"}, False),
    ({"field": "x", "equals": 1}, {"x": True}, False),
    ({"field": "x", "equals": True}, {"x": 1}, False),
    ({"field": "x", "equals": 1}, {"x": 1.0}, True),
    ({"field": "x", "equals": [1]}, {"x": [True]}, False),
    ({"field": "x", "equals": {"k": [0]}}, {"x": {"k": [False]}}, False),
    ({"field": "x", "in": ["p", 0]}, {"x": 0}, True),
    ({"field": "x", "in": ["p", 0]}, {"x": False}, False),
    ({"field": "x", "gt": 3}, {"x": 4}, True),
    ({"field": "x", "gt": 3}, {"x": 3}, False),
    ({"field": "x", "gt": 0}, {"x": True}, False),
    ({"field": "x", "gt": 3}, {"x": "4"}, False),
    ({"field": "x", "lt": 3}, {"x": None}, False),
    ({"field": "x", "lt": "b"}, {"x": "a"}, True),
    ({"field": "x", "exists": True}, {"x": None}, True),
    ({"field": "x", "exists": False}, {}, True),
    ({"field": "x", "exists": False}, [], True),
])
def test_condition(condition: Any, output: Any, taken: bool) -> None:
    assert next_step([route(**condition)], "a", output, STEPS) == ("c" if taken else "b")


def test_first_route_end_and_order() -> None:
    routes = [route(field="x", equals=1, to="end"), route()]
    assert next_step(routes, "a", {"x": 1}, STEPS) is None
    assert next_step(routes, "a", {"x": 2}, STEPS) == "c"
    assert next_step(routes, "b", {"x": 1}, STEPS) == "c"
    assert next_step(routes, "c", {}, STEPS) is None


@pytest.mark.parametrize("table", [
    {"equals": 1}, {"field": "x"}, {"field": "x", "gt": 1, "lt": 3}, {"field": "x", "exists": "yes"}, {"goto": "b"}])
def test_wrong_table(table: Any) -> None:
    with pytest.raises(ValidationError):
        route(**table)


def test_problems() -> None:
    assert problems([route(), route(to="end")], STEPS) == []
    assert len(problems([route(to="x")], STEPS)) == 1
    assert len(problems([route(**{"from": "end"})], STEPS)) == 1
    assert len(problems([route(to="a"), route(**{"from": "c", "to": "b"})], STEPS)) == 2
    assert problems([route()], [*STEPS, "end"])
