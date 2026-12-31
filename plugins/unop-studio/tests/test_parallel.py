"""A route with parallel branches in the graph, and a change of it."""

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from unop_daemon.workspace import Workspace

sys.path.insert(0, str(Path(__file__).parent))

import sample  # noqa: E402
from unop_studio import edit, graph  # noqa: E402

NAME = "triage/workflow.py"
LIST = {"from": "judge", "to": ["make", "done"], "join_to": "end"}


@pytest.fixture
def space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Workspace]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sample.make(tmp_path / "home", tmp_path / "work")
    found = Workspace(tmp_path / "work")
    yield found
    found.close()


def test_a_list_in_the_graph_and_in_the_file(space: Workspace) -> None:
    edit.apply(space, NAME, graph.versions(space.root / NAME), {"kind": "routes", "source": "routes.toml", "index": 0, "value": LIST})
    assert 'to = ["make", "done"]' in (space.root / "triage/routes.toml").read_text()
    found = graph.build(space, NAME)
    [node] = [node for node in found["nodes"] if node["kind"] == "route"]
    assert node["rows"] == [{"to": ["make", "done"], "join_to": "end", "text": "always"}]
    assert set(found["edges"]) == {("step:read", "step:judge"), ("step:judge", "route:judge"), ("route:judge", "step:make"), ("route:judge", "step:done"),
                                   ("step:make", "end"), ("step:done", "end")}


def test_a_wrong_list_changes_no_file(space: Workspace) -> None:
    before = (space.root / "triage/routes.toml").read_bytes()
    with pytest.raises(Exception, match="later step"):
        edit.apply(space, NAME, graph.versions(space.root / NAME), {"kind": "routes", "source": "routes.toml", "index": 0, "value": LIST | {"to": ["make", "read"]}})
    assert (space.root / "triage/routes.toml").read_bytes() == before
