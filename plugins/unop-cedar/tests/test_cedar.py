import asyncio
import json
from pathlib import Path

import pytest
from unop.contracts import Action, Request
from unop_cedar import CedarDriver

POLICY = '''
permit (principal, action == Action::"POST", resource == Connection::"tickets")
when { context.target like "https://tickets.example.com/v1/notes*" && context.undo };
forbid (principal, action == Action::"DELETE", resource);
forbid (principal, action, resource) when { context.args has count && context.args.count > 10 };
permit (principal == Step::"trusted", action, resource in Group::"lab");
'''


def ask(path: Path, op: str = "POST", target: str = "https://tickets.example.com/v1/notes", undo: str | None = "drop", step: str = "write",
        connection: str = "tickets", entities: str = "", **args: object) -> bool | None:
    action = Action("d", "run", step, Request(connection, op, target, args, None), undo, 1)  # type: ignore[arg-type]
    return asyncio.run(CedarDriver(policies=str(path), entities=entities).ask(action))


def test_decisions(tmp_path: Path) -> None:
    path = tmp_path / "unop.cedar"
    path.write_text(POLICY)
    assert ask(path) is True and ask(path, count=3, half=0.5, none=None, items=[1]) is True
    assert ask(path, op="DELETE") is False and ask(path, count=11) is False
    assert ask(path, undo=None) is None and ask(path, target="https://tickets.example.com/v1/users") is None
    assert ask(path, target='x"\\ like *') is None and ask(path, step='a", action, resource); //') is True
    entities = tmp_path / "entities.json"
    entities.write_text(json.dumps([{"uid": {"type": "Connection", "id": "web"}, "attrs": {}, "parents": [{"type": "Group", "id": "lab"}]}]))
    assert ask(path, connection="web", step="trusted") is None and ask(path, connection="web", step="trusted", entities=str(entities)) is True


def test_a_policy_that_fails_asks_a_person(tmp_path: Path) -> None:
    path = tmp_path / "unop.cedar"
    path.write_text("permit (principal, action, resource); forbid (principal, action, resource) when { context.absent };")
    assert ask(path) is None
    path.write_text("permit (principal")
    with pytest.raises(ValueError):
        CedarDriver(policies=str(path))
    with pytest.raises(ValueError, match="policies"):
        CedarDriver()
