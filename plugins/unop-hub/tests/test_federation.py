"""A hub above a hub. Real programs: global -> emea -> (paris -> far), direct, and away without a port."""

import http.client
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from unop_hub import channel
from unop_hub.federation import HubNode, join
from unop_hub.nodes import Config, HubError, NodeError, NodeTable, failed_steps

sys.path.insert(0, str(Path(__file__).parent))
from test_enterprise import FLOW, USERS, Program, program, token, wait  # noqa: E402, F401


FLAKY = FLOW.replace('name = "ask"', 'name = "flaky"').replace('step("work")', 'step("work", retries=1)').replace('return await ctx.agent.run("go", tools=["note"])', 'raise RuntimeError("no")')


def table(name: str, box: Program, kind: str = "server") -> str:
    file = "hub.token" if kind == "hub" else "daemon.token"
    return f'[nodes.{name}]\nkind = "{kind}"\nurl = "http://127.0.0.1:{box.port}"\ntoken_ref = "file://{box.config}/{file}"\n'


def make_hub(program: Any, name: str, text: str) -> Program:  # noqa: F811
    box: Program = program(name, "unop_hub", "--port", "0")
    (box.config / "hub.toml").write_text(text)
    box.start()
    return box


@pytest.fixture
def pyramid(program: Callable[..., Program], tmp_path: Path) -> dict[str, Program]:  # noqa: F811
    boxes = {name: program(name, "unop_daemon.server", "--port", "0") for name in ("direct", "far")}
    for box in boxes.values():
        box.start()
    boxes["paris"] = make_hub(program, "paris", table("far", boxes["far"]))
    boxes["emea"] = make_hub(program, "emea", USERS + table("direct", boxes["direct"]) + table("paris", boxes["paris"], "hub") + '[nodes.away]\nmode = "outbound"\ntoken_ref = "env://NODE"\n')
    boxes["away"] = program("away", "unop_hub.agent", "--hub", f"http://127.0.0.1:{boxes['emea'].port}", "--token-ref", "env://NODE", "--root", str(tmp_path / "away/work"))
    boxes["away"].start()
    boxes["world"] = make_hub(program, "world", USERS + table("emea", boxes["emea"], "hub"))
    wait(lambda: [row["name"] for row in rows(boxes["world"]) if row["reachable"]] == ["emea", "emea.direct", "emea.paris", "emea.paris.far", "emea.away"])
    return boxes


def rows(box: Program) -> Any:
    return box.send("GET", "/api/nodes")[1]


def test_drill_down_actions_and_actors_through_three_levels(pyramid: dict[str, Program]) -> None:
    world = pyramid["world"]
    found = {row["name"]: row for row in rows(world)}
    assert {name: (row["kind"], row["hub"], row["mode"]) for name, row in found.items()} == {
        "emea": ("hub", None, "direct"), "emea.direct": ("server", "emea", "direct"), "emea.paris": ("hub", "emea", "direct"),
        "emea.paris.far": ("server", "emea.paris", "direct"), "emea.away": ("server", "emea", "outbound")}
    for name, box in (("emea.direct", "direct"), ("emea.away", "away"), ("emea.paris.far", "far")):
        base = f"/api/nodes/{name}"
        assert [item["path"] for item in world.send("GET", f"{base}/workflows")[1]] == ["ask.py"]
        assert world.send("GET", f"{base}/workspaces/default/workflows/plan?path=ask.py")[1]["workflow"] == "ask"
        assert world.send("POST", f"{base}/runs", {"path": "ask.py", "as": "somebody-else"}, "viewer")[0] == 403
        status, run = world.send("POST", f"{base}/runs", {"path": "ask.py", "as": "somebody-else"}, "operator")
        assert status == 202, run
        item = wait(lambda name=name: next((row for row in world.send("GET", "/api/approvals", user="viewer")[1] if row["node"] == name), None))
        assert item["run_id"] == run["run_id"] and item["workspace"] == "default"
        detail = world.send("GET", f"{base}/runs/{run['run_id']}")[1]
        assert (detail["state"], detail["node"], detail["workspace"]) == ("WAITING_APPROVAL", name, "default")
        address = f"{base}/workspaces/{item['workspace']}/approvals/{item['approval_id']}"
        assert world.send("POST", address, {"grant": True}, "operator")[0] == 403
        assert world.send("POST", address, {"grant": True}, "approver")[0] == 202
        wait(lambda name=name: next(row for row in world.send("GET", "/api/runs")[1] if row["node"] == name)["state"] == "SUCCEEDED")
        assert pyramid[box].actors()["approval.GRANTED"] == f"hub/approver-1 (uid:{os.getuid()})"
        assert "somebody-else" not in str(pyramid[box].actors())
        assert world.send("POST", f"{base}/runs/{run['run_id']}/rollback", {})[0] in (202, 409)
    answer = world.send("GET", "/api/query?group_by=node")[1]
    assert answer["complete"] and [(row["group"], row["count"]) for row in answer["rows"]] == [("emea.away", 1), ("emea.direct", 1), ("emea.paris.far", 1)]
    assert world.send("GET", "/api/query?node=emea.paris.far&step=work")[1]["rows"][0]["count"] == 1
    [line] = world.send("GET", "/api/query?duration=1")[1]["rows"]
    assert line["count"] == 3 and line["duration_s"]["known"] == 3
    assert world.send("GET", "/api/nodes/emea.absent/status")[0] == 404 and world.send("GET", "/api/query?node=emea.absent")[0] == 400
    status, page = world.send("GET", "/api/fleet?limit=1", user="viewer")
    assert status == 200 and len(page["runs"]) == 1 and len(page["nodes"]) == 5


def test_stop_all_goes_down_and_a_lost_hub_is_shown(pyramid: dict[str, Program]) -> None:
    world = pyramid["world"]
    status, answer = world.send("POST", "/api/kill-all", {})
    assert status == 200 and {row["node"] for row in answer["nodes"]} == {"emea.direct", "emea.paris.far", "emea.away"} and answer["all_stopped"]
    for name in ("direct", "far", "away"):
        with sqlite3.connect(pyramid[name].root / ".runtime/journal.db") as journal:
            assert journal.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
    wait(lambda: all(row["halted"] for row in rows(world)))
    assert world.send("POST", "/api/nodes/emea.paris.far/rearm", {})[0] == 200
    wait(lambda: {row["name"]: row["halted"] for row in rows(world)}["emea.paris.far"] is False)
    pyramid["emea"].stop()
    wait(lambda: not any(row["reachable"] for row in rows(world)))
    assert "the hub emea does not answer" in next(row["error"] for row in rows(world) if row["name"] == "emea.away")
    status, answer = world.send("POST", "/api/kill-all", {})
    assert status == 207 and answer["all_stopped"] is False


def test_metrics_of_a_hub(pyramid: dict[str, Program]) -> None:
    world = pyramid["world"]
    world.config.joinpath("scrape.token").write_text(token("scrape"))
    (world.config / "hub.toml").write_text(f'metrics_token_ref = "file://{world.config}/scrape.token"\n' + (world.config / "hub.toml").read_text())
    world.stop()
    world.start()
    assert world.send("GET", "/api/nodes", user="scrape")[0] == 401  # it opens /metrics only
    assert world.send("GET", "/metrics", user="nobody")[0] == 401
    run = wait(lambda: world.send("POST", "/api/nodes/emea.away/runs", {"path": "ask.py"})[1].get("run_id"))
    wait(lambda: next((row for row in world.send("GET", "/api/runs")[1] if row["run_id"] == run and row["state"] == "WAITING_APPROVAL"), None))
    (pyramid["far"].root / "flaky.py").write_text(FLAKY)
    failed = 'unop_step_failures_total{node="emea.paris.far",workspace="default",workflow="flaky",step="work"} 2'
    assert world.send("POST", "/api/nodes/emea.paris.far/runs", {"path": "flaky.py"})[1].get("run_id")
    wait(lambda: failed in read(world, "scrape"))  # two attempts
    wait(lambda: 'workflow="flaky",state="FAILED"} 1' in read(world, "scrape"))
    assert failed in read(world, "scrape")  # a later look does not count them again
    text = read(world, "scrape")
    place = 'node="emea.away",workspace="default",workflow="ask"'
    assert f"unop_runs_waiting_approval{{{place}}} 1" in text and f'unop_runs_total{{{place},state="WAITING_APPROVAL"}} 1' in text
    assert "unop_hub_nodes_online 3" in text and "unop_hub_nodes 3" in text and 'unop_hub_node_up{node="emea.paris"} 1' in text
    assert re.search(r'^unop_hub_outbound_slots_used\{node="away"\} [1-9]', read(pyramid["emea"], ""), re.M)
    assert "unop_active_remote_sessions 0" in text and token("scrape") not in text


def read(box: Program, user: str) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", box.port, timeout=20)
    connection.request("GET", "/metrics", headers={"Authorization": f"Bearer {token(user) if user else (box.config / 'hub.token').read_text().strip()}"})
    reply = connection.getresponse()
    assert reply.status == 200 and reply.headers["Content-Type"].startswith("text/plain; version=0.0.4")
    return reply.read().decode()


def hub_node(name: str = "emea", **more: Any) -> HubNode:
    return HubNode(name, NodeTable(kind="hub", url="http://127.0.0.1:1", token_ref="env://X", **more))


def member(name: str, **more: Any) -> dict[str, Any]:
    return {"name": name, "kind": "server", "hub": None, "reachable": True, "workspaces": [{"name": "default", "default": True, "halted": False}], **more}


def test_a_circle_and_a_wrong_form_are_refused() -> None:
    node = hub_node()
    node.own = "me"
    node._keep({"id": "b", "nodes": [member("one")], "runs": [], "approvals": []})
    assert [row["name"] for row in node.rows()] == ["emea", "emea.one"]
    for value, message in (({"id": "me", "nodes": [], "runs": [], "approvals": []}, "circle"), ({"id": "b", "nodes": [member("x", kind="hub", id="me")], "runs": [], "approvals": []}, "circle"),
                           ({"id": "b", "nodes": [member("../x")], "runs": [], "approvals": []}, "wrong form"), ({"id": "b", "nodes": [member("a.b.c.d.e")], "runs": [], "approvals": []}, "wrong form"),
                           ({"id": "b", "nodes": [], "runs": [{"node": "one", "workspace": "default"}], "approvals": []}, "wrong form"),
                           ({"id": "b", "nodes": [], "runs": [{"node": [], "workspace": "default"}], "approvals": []}, "wrong form"), ([], "wrong form"), ({"id": "b"}, "wrong form")):
        with pytest.raises(NodeError, match=message):
            node._keep(value)
        assert node.member("one"), value  # the last good data stays
    assert node.member("x") is None
    with pytest.raises(HubError, match="cannot be outbound"):
        HubNode("a", NodeTable(kind="hub", mode="outbound", token_ref="env://X"))
    assert isinstance(channel.load(Config(nodes={"a": NodeTable(kind="hub", url="http://127.0.0.1:1", token_ref="env://X")}))[0], HubNode)


def test_failed_steps_of_an_untrusted_server() -> None:
    assert failed_steps({"failed_steps": {"a": 2, "b": -1, "c": True, "d": "9", "e": 1.5}}) == {"a": 2}
    assert failed_steps({}) == failed_steps({"failed_steps": [1]}) == {}


def test_join_adds_the_rows_of_one_group() -> None:
    def row(count: int, known: int, average: float | None, maximum: float | None) -> dict[str, Any]:
        return {"group": "g", "count": count, "failures": 1, "input_tokens": 2, "output_tokens": 3, "models": [f"m{count}"], "duration_ms": {"known": known, "average": average, "maximum": maximum}}
    assert join([row(1, 1, 10, 10), row(3, 3, 30, 50), row(2, 0, None, None)]) == {
        "group": "g", "count": 6, "failures": 3, "input_tokens": 6, "output_tokens": 9, "models": ["m1", "m2", "m3"], "duration_ms": {"known": 4, "average": 25.0, "maximum": 50}}
