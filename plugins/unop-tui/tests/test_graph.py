"""The graph as text and as an image."""

import re
import struct
import time
import zlib
from pathlib import Path

import pytest
from unop_tui import graphics
from unop_tui.graph import Graph, GraphError, Node, build, captions, draw, layout, live, read
from unop_tui.screen import line

EXAMPLES = Path(__file__).parents[3] / "examples"


def text(graph: Graph, columns: int = 110) -> str:
    rows = draw(graph, columns)
    assert len({len(row) for row in rows}) <= 1
    return "\n".join(line(row, False) for row in rows)


def plan(*steps: str, **keys: object) -> dict[str, object]:
    return {"workflow": "w", "steps": list(steps), "routes": [], "requests": [], "approvals": [], "subflows": {}, "problems": []} | keys


def source(*steps: str, main: str = "") -> str:
    return "\n".join(f"@wf.step({name!r})\nasync def f_{name}(ctx): ...\n" for name in steps) + (f"@wf.main\nasync def main(ctx):\n{main}" if main else "")


def test_parallel_branches() -> None:
    graph = read(EXAMPLES / "parallel-release-check/workflow.py")
    assert [(a, b) for a, b in graph.edges if a == "release"] == [("release", f"check_{name}") for name in ("api", "web", "worker")]
    shown = text(graph)
    row = next(row for row in shown.split("\n") if "check_api" in row)
    assert "check_web" in row and "check_worker" in row and "after all branches" in shown
    assert "ASK POST releases/v1/releases" in shown and "undo: remove_release" in shown and shown.count("▼") == 4
    assert all(char not in shown for char in "\x1b\t")


def test_a_linear_flow_with_main() -> None:
    graph = read(EXAMPLES / "bounded-refund-approval/workflow.py")
    assert graph.edges == [("check_refund", "settle_refund"), ("settle_refund", "end")]
    assert "ASK a person" in text(graph) and "no undo" in text(graph) and "@wf.main" in captions(graph)[0]


@pytest.mark.parametrize("main, edges", [
    ("    a = await f_a(ctx)\n    if a:\n        await f_b(ctx)\n    await f_c(ctx)\n", [("a", "b"), ("a", "c"), ("b", "c"), ("c", "end")]),
    ("    await f_a(ctx)\n    await asyncio.gather(f_b(ctx), f_c(ctx))\n", [("a", "b"), ("a", "c"), ("b", "end"), ("c", "end")]),
    ("    if await f_a(ctx):\n        return await f_b(ctx)\n    raise ValueError(await f_c(ctx))\n", [("a", "b"), ("b", "end"), ("a", "c")]),
    ("    try:\n        await f_a(ctx)\n    except ValueError:\n        await f_b(ctx)\n    await f_c(ctx)\n", [("a", "b"), ("a", "c"), ("b", "c"), ("c", "end")]),
    ("    for x in await f_a(ctx):\n        await f_b(ctx)\n        await f_a(ctx)\n", [("a", "b"), ("b", "a"), ("a", "end")]),
])
def test_the_order_in_main(main: str, edges: list[tuple[str, str]]) -> None:
    graph = build(plan("a", "b", "c"), source("a", "b", "c", main=main))
    assert sorted(graph.edges) == sorted(edges)
    assert text(graph) and graphics.render(graph, 100)
    assert ("run again" in str(captions(graph))) == (("b", "a") in edges)


def test_routes_with_a_condition_and_a_join() -> None:
    routes = [{"from": "a", "field": "level", "gt": 3, "to": "c"}, {"from": "a", "to": ["b", "c"], "join": "any", "join_to": "d"}]
    graph = build(plan("a", "b", "c", "d", routes=routes), source("a", "b", "c", "d"))
    assert "level > 3: c" in text(graph) and "after the first branch" in text(graph)


def test_no_line_shows_an_edge_that_does_not_exist() -> None:
    """All graphs from these edges: skipped layers, joins, and crossings."""
    kinds = ("ab", "ac", "bd", "cd", "ad", "be", "cf", "df", "ef")
    for number in range(1 << len(kinds)):
        pairs = [(kind[0], kind[1]) for index, kind in enumerate(kinds) if number >> index & 1]
        found = layout(Graph("g", {name: Node(name * 5) for name in "abcdef"}, pairs), 200)
        spans = [(x1, y1, y2) if x1 == x2 else (-1 - y1, x1, x2) for x1, y1, x2, y2 in found.lines if (x1, y1) != (x2, y2)]
        for index, (place, first, last) in enumerate(spans):  # two lines can cross, but never have a part in common
            assert not any(place == other and max(first, start) < min(last, end) for other, start, end in spans[index + 1:]), pairs
        for box in found.boxes:
            assert not any(x1 < box.x + box.width and x2 >= box.x and y1 < box.y + box.height and y2 >= box.y for x1, y1, x2, y2 in found.lines), pairs
        entered = [box.node.title[0] for box in found.boxes for x, y in found.arrows if box.node and y == box.y - 1 and box.x < x < box.x + box.width - 1]
        assert len(entered) == len(found.arrows) and set(entered) == {end for _, end in pairs}, pairs


def test_hostile_and_wide_names() -> None:
    bad = "\x1b]0;x\x07日本\x9b31m"
    graph = build(plan(bad), f"@wf.step({bad!r})\nasync def f(ctx): ...\n")
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", text(graph) + graph.name) and not graphics.supported(graph)
    assert graphics.render(graph, 80)
    narrow = Graph("g", {f"step_{index}": Node("x" * 200) for index in range(9)}, [])
    assert "…" in text(narrow, 40)


def test_no_steps_and_no_plan(tmp_path: Path) -> None:
    empty = build(plan(), "")
    assert text(empty) == "" and graphics.render(empty, 80) is None
    with pytest.raises(GraphError):
        read(tmp_path / "absent.py")
    huge = Graph("g", {str(index): Node("x") for index in range(3000)}, [(str(index), str(index + 1)) for index in range(2999)])
    assert graphics.render(huge, 80) is None  # larger than a terminal takes


def test_the_state_of_a_run() -> None:
    graph = live(read(EXAMPLES / "parallel-release-check/workflow.py"), [{"type": "attempt.RUNNING", "step": "release"}, {"type": "attempt.SUCCEEDED", "step": "release"},
                                                                       {"type": "run.RUNNING", "step": None}])
    assert graph.nodes["release"].tone == "ok" and graph.nodes["release"].lines[0] == ("SUCCEEDED", "ok") and "SUCCEEDED" in text(graph)


def pixels(png: bytes) -> tuple[int, int, bytes, bytes]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at, chunks = 8, []
    while at < len(png):
        size, = struct.unpack(">I", png[at:at + 4])
        kind, data = png[at + 4:at + 8], png[at + 8:at + 8 + size]
        assert struct.unpack(">I", png[at + 8 + size:at + 12 + size])[0] == zlib.crc32(kind + data)
        chunks.append((kind, data))
        at += 12 + size
    assert [kind for kind, _ in chunks] == [b"IHDR", b"PLTE", b"IDAT", b"IEND"] and chunks[-1][1] == b""
    width, height, depth, color, *rest = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (depth, color, rest) == (8, 3, [0, 0, 0])
    return width, height, chunks[1][1], zlib.decompress(chunks[2][1])


@pytest.mark.parametrize("name", ["parallel-release-check", "bounded-refund-approval", "noc-incident-triage"])
def test_the_image(name: str) -> None:
    graph = read(EXAMPLES / name / "workflow.py")
    graphics.render(graph, 100)
    start = time.perf_counter()
    made = graphics.render(graph, 100)
    spent = time.perf_counter() - start
    assert made
    png, columns, rows = made
    width, height, palette, data = pixels(png)
    assert (width, height) == (columns * graphics.CELL_W, rows * graphics.CELL_H) and len(data) == height * (width + 1)
    assert not any(data[::width + 1]) and max(data) < len(palette) // 3 <= 256 and len(set(data)) > 20  # no filter, each color exists, and it is not empty
    assert len(png) < 40_000 and spent < 0.5  # the target is 0.05 s. A busy computer needs more


def test_the_font_has_each_character() -> None:
    assert len(graphics.CHARS) == 96 and all(any(graphics.CHARS[char]) for char in graphics.CHARS if char != " ")
