"""Roles and tokens."""

import pytest
from unop_access import Access, AccessError, permits
from unop_ui import users

RUN, APPROVE = ["runs", "runs/a/resume", "runs/a/pause", "runs/a/steer", "runs/a/replay", "runs/a/fork"], ["approvals/a"]
ADMIN = ["runs/a/rollback", "runs/a/kill", "kill-all", "rearm", "sql", "runs/a/new-action", "runs/a/b/resume", "approvals/a/b", "workspaces/kill-all"]


@pytest.mark.parametrize("base", ["/api/", "/api/workspaces/w/", "/api/nodes/n/", "/api/nodes/n/workspaces/w/"])
def test_the_role_matrix(base: str) -> None:
    for role, allowed in {"viewer": [], "operator": RUN, "approver": APPROVE, "admin": RUN + APPROVE + ADMIN}.items():
        assert permits(role, "GET", base + "runs")  # type: ignore[arg-type]
        assert [path for path in RUN + APPROVE + ADMIN if permits(role, "POST", base + path)] == allowed  # type: ignore[arg-type]


def test_a_name_in_the_address_gives_no_right() -> None:
    for path in ("/api/nodes/runs", "/api/workspaces/runs", "/api/nodes/approvals/x", "/api/workspaces/kill-all", "/api/nodes/n/workspaces/kill-all", "/runs", "/api//runs"):
        assert not permits("operator", "POST", path) and not permits("approver", "POST", path)


def test_tokens_and_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALICE", "a" * 40)
    access = Access("t" * 40, {"alice": {"token_ref": "env://ALICE", "role": "approver"}}, "test")
    assert access.by_token("a" * 40) == access.by_cookie(access.cookie("a" * 40)) == ("alice", ("approver",))
    assert access.by_token("t" * 40) == ("admin", ("admin",))
    assert access.by_token("") is access.by_token("a" * 39) is access.by_cookie("a" * 40) is access.by_token("\udc80") is None
    assert {"a" * 40, "t" * 40} < access.secrets()


@pytest.mark.parametrize("name, value, message", [("bob", "short", "32 characters"), ("bob", "t" * 40, "same token"), ("admin", "b" * 40, "for the token"),
                                                  ("a\nb", "b" * 40, "lowercase"), ("bob", None, "not available")])
def test_unsafe_users_are_refused(monkeypatch: pytest.MonkeyPatch, name: str, value: str | None, message: str) -> None:
    monkeypatch.delenv("BOB", raising=False)
    if value:
        monkeypatch.setenv("BOB", value)
    with pytest.raises(AccessError, match=message) as caught:
        Access("t" * 40, {name: {"token_ref": "env://BOB", "role": "viewer"}}, "test")
    assert value is None or value not in str(caught.value)


@pytest.mark.parametrize("table", [{"token_ref": "env://A", "role": "root"}, {"token_ref": "env://A"}, {"token_ref": "env://A", "role": "viewer", "x": 1}, "x"])
def test_a_wrong_table_stops_the_start(table: object) -> None:
    with pytest.raises(AccessError, match="user bob"):
        Access("t" * 40, {"bob": table}, "test")


def test_a_page_gets_only_the_actions_of_its_user(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = ["resume", "settle", "pause", "steer", "replay", "fork"]
    panels = [{"name": "studio", "title": "Studio", "actions": ["dry-run", "edit", "create", "approve"]}]
    for role, can, shown in (("viewer", [], []), ("operator", ["run", "dry-run", *steps], ["dry-run"]), ("approver", ["approve"], ["approve"]),
                             ("admin", [*users.ADDRESS], ["dry-run", "edit", "create", "approve"])):
        monkeypatch.setenv("ANN", "a" * 40)
        access = Access("t" * 40, {"ann": {"token_ref": "env://ANN", "role": role}}, "test")
        page = users.page(access, access.by_token("a" * 40), True, panels)
        assert page == {"panels": [panels[0] | {"actions": shown}], "user": {"name": "ann", "can": can}, "sign_out": True}
    assert users.page(None, None, False, panels) == {"panels": panels, "sign_out": False}  # no users: the page offers each action
