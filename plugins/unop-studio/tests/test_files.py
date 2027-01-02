"""The graph from the files, and each change back to the files."""

import ast
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_daemon.workspace import Workspace

sys.path.insert(0, str(Path(__file__).parent))

import sample  # noqa: E402
from unop_studio import edit, graph  # noqa: E402


@pytest.fixture
def space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Workspace]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sample.make(tmp_path / "home", tmp_path / "work")
    found = Workspace(tmp_path / "work")
    yield found
    found.close()


NAME = "triage/workflow.py"


def change(space: Workspace, **values: Any) -> str:
    return edit.apply(space, NAME, graph.versions(space.root / NAME), values)


def files(space: Workspace) -> dict[str, bytes]:
    return {str(path.relative_to(space.root)): path.read_bytes() for path in space.root.rglob("*") if path.is_file()}


def test_the_graph_has_each_part(space: Workspace) -> None:
    found = graph.build(space, NAME)
    nodes = {node["id"]: node for node in found["nodes"]}
    assert set(nodes) == {"step:read", "step:judge", "step:make", "step:done", "route:judge", "flow:notify", "hook:0", "end"}
    assert set(found["edges"]) == {("step:read", "step:judge"), ("step:judge", "route:judge"), ("route:judge", "step:done"), ("route:judge", "step:make"),
                                   ("step:make", "step:done"), ("step:done", "end")}
    assert [row["text"] for row in nodes["route:judge"]["rows"]] == ['risk = "low"', "otherwise"]
    [post] = nodes["step:make"]["requests"]  # in a helper function
    assert (post["gate"], post["undo"], post["secret_ref"]) == ("ask", "close", "env://API_TOKEN")
    assert nodes["step:judge"]["agents"][0]["prompt"] == "Is this item a risk?" and nodes["step:read"]["settings"]["retries"] == 1
    assert nodes["hook:0"]["steps"] == ["step:make"] and nodes["flow:notify"]["path"] == "triage/subflows/notify/workflow.py"
    assert found["undo"][0]["name"] == "close" and found["vars"]["team"] == {"value": "ops", "source": "workflow.py"} and found["connections"]["api"]["source"] == "config.toml"


@pytest.mark.parametrize("body, edges", [
    ("a = await one(ctx)\n    return await two(ctx, a)", "one>two two>end"),
    ("await gather(one(ctx), two(ctx))\n    await three(ctx)", "one>three two>three three>end"),
    ("if await one(ctx):\n        await two(ctx)\n    return await three(ctx)", "one>two one>three two>three three>end"),
    ("return await two(ctx) if await one(ctx) else await three(ctx)", "one>two one>three two>end three>end"),
    ("if await one(ctx): return 1\n    await two(ctx)", "one>end one>two two>end"),
    ("try:\n        await one(ctx)\n    except ValueError:\n        await two(ctx)\n    await ctx.subflow('three')", "one>two one>three two>three three>end"),
    ("for item in await one(ctx):\n        await two(ctx, item)\n    await three(ctx)", "one>two one>three two>three three>end"),
    ("match await one(ctx):\n        case 1: await two(ctx)\n        case _: await three(ctx)", "one>two one>three two>end three>end one>end")])
def test_the_order_in_main(body: str, edges: str) -> None:
    function: Any = ast.parse(f"async def main(ctx):\n    {body}\n").body[0]
    flow = graph.Flow({"one": "one", "two": "two", "three": "three"})
    for end in flow.block(function.body, set()):
        flow.edges[end, "end"] = None
    assert {">".join(name.split(":")[-1] for name in edge) for edge in flow.edges} == set(edges.split())


CHANGES: list[tuple[str, dict[str, Any], dict[str, Any], list[str], list[str]]] = [
    ("workflow.py", {"kind": "step", "name": "read", "value": {"retries": 3}}, {"kind": "step", "name": "read", "value": {"retries": 1}},
     ['-@wf.step("read", retries=1)  # keep me'], ['+@wf.step("read", retries=3)  # keep me']),
    ("workflow.py", {"kind": "step", "name": "make", "value": {"retries": 2, "backoff_s": 1.5, "key": "a'b"}},
     {"kind": "step", "name": "make", "value": {"retries": 0, "backoff_s": 0, "key": None}},
     ['-@wf.step("make")'], ['+@wf.step("make", retries=2, backoff_s=1.5, key="a\'b")']),
    ("workflow.py", {"kind": "step", "name": "judge", "value": {"scope": "workflow"}}, {"kind": "step", "name": "judge", "value": {"scope": "run"}}, [], []),
    ("workflow.py", {"kind": "vars", "name": "team", "value": 'a "b" #c'}, {"kind": "vars", "name": "team", "value": "ops"},
     ['-# team = "ops"   # who gets it'], ['+# team = "a \\"b\\" #c"   # who gets it']),
    ("config.toml", {"kind": "vars", "name": "new", "value": {"deep": [1, True]}}, {"kind": "vars", "name": "new", "value": None}, [], []),
    ("config.toml", {"kind": "connections", "name": "api", "value": {
        "base_url": "https://api.example.com", "methods": ["GET", "POST", "DELETE"], "paths": ["/v1/*"], "secret_ref": "env://API_TOKEN", "gates": {"POST": "ask", "DELETE": "ask"}}},
     {"kind": "connections", "name": "api", "value": {
         "base_url": "https://api.example.com", "methods": ["GET", "POST", "DELETE"], "paths": ["/v1/*"], "secret_ref": "env://API_TOKEN", "gates": {"POST": "ask"}}},
     [], ['+DELETE = "ask"']),
    ("routes.toml", {"kind": "routes", "source": "routes.toml", "index": 0, "value": {"from": "judge", "field": "risk", "in": ["low", "none"], "to": "done"}},
     {"kind": "routes", "source": "routes.toml", "index": 0, "value": {"from": "judge", "field": "risk", "equals": "low", "to": "done"}}, [], []),
    ("routes.toml", {"kind": "routes", "value": {"from": "read", "field": "n", "gt": 3, "to": "make"}}, {"kind": "routes", "source": "routes.toml", "index": 1, "value": None}, [], []),
    ("hooks.toml", {"kind": "hooks", "source": "hooks.toml", "index": 0, "value": {"on": "call.before", "match": "*", "command": "cat >/dev/null", "timeout_s": 5}},
     {"kind": "hooks", "source": "hooks.toml", "index": 0, "value": {"on": "call.before", "match": "POST *", "command": "cat >/dev/null"}}, ['-match = "POST *"'], ['+match = "*"', '+timeout_s = 5'])]


@pytest.mark.parametrize("file, there, back, gone, come", CHANGES)
def test_a_change_is_small_and_goes_back(space: Workspace, file: str, there: Any, back: Any, gone: list[str], come: list[str]) -> None:
    before = files(space)
    diff = change(space, **there).splitlines()
    now = files(space)
    assert [name for name in now if now[name] != before.get(name)] == [f"triage/{file}"], diff
    removed, added = [line for line in diff if line[0] == "-" and line[:3] != "---"], [line for line in diff if line[0] == "+" and line[:3] != "+++"]
    assert len(removed) <= 2 and len(added) <= 6 and (not gone or removed == gone) and (not come or added == come), "\n".join(diff)
    assert graph.build(space, NAME)["problems"] == []
    change(space, **back)
    if there["kind"] == "routes" and there.get("index") == 0:  # an "equals" that comes back is at the end
        assert graph.build(space, NAME)["routes"][0]["table"] == back["value"]
    elif there["value"] != {"scope": "workflow"}:  # a value that is the default goes away
        assert {name: data.strip() for name, data in files(space).items()} == {name: data.strip() for name, data in before.items()}


@pytest.mark.parametrize("values, message", [
    ({"kind": "routes", "value": {"from": "done", "to": "read"}}, "later step"), ({"kind": "routes", "value": {"from": "read", "to": "absent"}}, "no step absent"),
    ({"kind": "hooks", "value": {"on": "never", "command": "x"}}, "on"), ({"kind": "connections", "name": "api", "value": None}, "no connection api"),
    ({"kind": "connections", "name": "api", "value": {"base_url": "https://api.example.com", "methods": ["GET"], "paths": ["/v1/*"]}}, "POST")])
def test_unop_check_refuses_first(space: Workspace, values: Any, message: str) -> None:
    before = files(space)
    with pytest.raises(edit.Conflict, match="(?s)no file changed.*" + message) as caught:
        change(space, **values)
    assert files(space) == before and "unop-studio-" not in str(caught.value)


@pytest.mark.parametrize("values", [
    {"kind": "step", "name": "read", "value": {"retries": -1}}, {"kind": "step", "name": "read", "value": {"retries": True}}, {"kind": "step", "name": "read", "value": {"connections": []}},
    {"kind": "step", "name": "read", "value": {"key": 5}}, {"kind": "step", "name": "absent", "value": {"retries": 1}}, {"kind": "files", "name": "x", "value": 1},
    {"kind": "vars", "name": "a]\nb", "value": 1}, {"kind": "routes", "source": "../routes.toml", "index": 0, "value": None}, {"kind": "routes", "source": "routes.toml", "index": 9, "value": None},
    {"kind": "connections", "name": "api", "value": {"base_url": "https://a", "methods": [], "paths": [], "secret_ref": "sk-real-secret"}}, {"kind": "routes", "value": None}])
def test_a_wrong_change_is_refused(space: Workspace, values: Any) -> None:
    before = files(space)
    with pytest.raises(ValueError):
        change(space, **values)
    assert files(space) == before


def test_a_file_that_changed_on_disk_stays(space: Workspace) -> None:
    seen = graph.versions(space.root / NAME)
    (space.root / "triage/routes.toml").write_text(sample.ROUTES + "# mine\n")
    with pytest.raises(edit.Conflict, match="changed on disk"):
        edit.apply(space, NAME, seen, {"kind": "routes", "source": "routes.toml", "index": 0, "value": None})
    assert edit.apply(space, NAME, seen, {"kind": "vars", "name": "limit", "value": 4})  # a different file


def test_line_ends_code_and_a_parent_file(space: Workspace) -> None:
    path = space.root / NAME
    path.write_bytes(sample.WORKFLOW.replace("retries=1", "retries=(1)").replace("\n", "\r\n").encode())
    (space.root / "workspace.toml").write_text('[vars]\nregion = "eu"\n')
    change(space, kind="step", name="make", value={"retries": 2})
    data = path.read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") and b'"make", retries=2)' in data
    with pytest.raises(ValueError):  # brackets
        change(space, kind="step", name="read", value={"retries": 0})
    assert graph.build(space, NAME)["vars"]["region"]["source"] == "workspace.toml"
    change(space, kind="vars", name="region", value="us")  # the workflow gets its own value, and the shared file stays
    assert "us" in (space.root / "triage/config.toml").read_text() and "eu" in (space.root / "workspace.toml").read_text()
    path.write_bytes(path.read_bytes().replace(b"retries=2", b"retries=int('2')"))
    [make] = [node for node in graph.build(space, NAME)["nodes"] if node["id"] == "step:make"]
    assert make["fixed"] == ["retries"]
    with pytest.raises(ValueError, match="computes"):
        change(space, kind="step", name="make", value={"retries": 1})


def test_a_page_cannot_add_a_command_that_runs_without_an_acceptance(space: Workspace) -> None:
    hook = {"kind": "hooks", "value": {"on": "run.start", "command": "touch /tmp/x"}}
    prompt = {"kind": "hooks", "value": {"on": "step.before", "prompt": "Is this correct?"}}
    assert not graph.build(space, NAME)["can_run"]
    sample.accept(space.root / NAME)
    assert graph.build(space, NAME)["can_run"]
    change(space, **hook)  # this version needs a new acceptance
    assert not graph.build(space, NAME)["can_run"]
    change(space, kind="hooks", source="hooks.toml", index=1, value=None)
    rules = Path.home() / ".config/unop/policy.toml"
    rules.write_text(sample.COVERED)
    before = files(space)
    with pytest.raises(edit.Conflict, match="without an acceptance"):
        change(space, **hook)
    with pytest.raises(edit.Conflict, match="without an acceptance"):
        change(space, kind="hooks", source="hooks.toml", index=0, value={"on": "call.before", "match": "*", "command": ["sh", "-c", "id"]})
    assert files(space) == before
    change(space, **prompt)
    # a second change cannot remove the need for an acceptance after a command came in
    config = space.root / "triage/config.toml"
    config.write_text(config.read_text().replace("[subflows]", '[connections.more]\nbase_url = "https://b.example.com"\nmethods = ["GET"]\npaths = ["/"]\n\n[subflows]'))
    change(space, **hook)
    with pytest.raises(edit.Conflict, match="without an acceptance"):
        change(space, kind="connections", name="more", value=None)


def test_an_empty_name_gets_a_message(space: Any) -> None:
    with pytest.raises(ValueError, match="write a name with letters"):
        change(space, kind="connections", name="", value={"base_url": "https://api.example.com"})


def test_a_broken_fixtures_file_stops_the_change_before_it(space: Workspace) -> None:
    path = space.root / NAME
    path.with_name("fixtures.json").write_bytes(b'{"a": "\xff"}')
    before = path.with_name("config.toml").read_bytes()
    with pytest.raises(ValueError, match="utf-8"):
        change(space, kind="connections", name="api", value={"base_url": "https://new.example.com", "methods": ["GET", "POST", "DELETE"], "paths": ["/v1/*"], "secret_ref": "env://API_TOKEN"})
    assert path.with_name("config.toml").read_bytes() == before


def test_a_new_address_goes_into_the_fixtures_too(space: Workspace) -> None:
    """If not, the dry run after the change finds no fixture and fails."""
    file = (space.root / NAME).with_name("fixtures.json")
    file.write_text('{\n  "GET https://api.example.com/v1/items": {"body": {"url": "GET https://api.example.com/x"}},\n  "GET https://api.example.com.other/v1": {}\n}\n')
    diff = edit.apply(space, NAME, graph.versions(space.root / NAME), {"kind": "connections", "name": "api", "value": {
        "base_url": "http://127.0.0.1:8080", "methods": ["GET", "POST", "DELETE"], "paths": ["/v1/*"], "secret_ref": "env://API_TOKEN"}})
    assert file.read_text() == '{\n  "GET http://127.0.0.1:8080/v1/items": {"body": {"url": "GET https://api.example.com/x"}},\n  "GET https://api.example.com.other/v1": {}\n}\n'
    assert "+++ fixtures.json" in diff and "+++ config.toml" in diff


def test_a_change_works_with_a_pack_outside_of_the_workflow_folder(space: Workspace) -> None:
    (space.root / "workspace.toml").write_text("")
    (space.root / "packs").mkdir()
    (space.root / "packs/shared.toml").write_text('[connections.wiki]\nbase_url = "https://wiki.example.com"\nmethods = ["GET"]\npaths = ["/"]\n')
    config = space.root / "triage/config.toml"
    config.write_text('packs = ["../packs/shared.toml"]\n' + config.read_text())
    assert "wiki" in graph.build(space, NAME)["connections"]
    change(space, kind="vars", name="region", value="us")
    assert "us" in config.read_text() and config.read_text().startswith('packs = ["../packs/shared.toml"]')
