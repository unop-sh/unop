"""GET /api/plugins?path= and POST /api/plugins/toggle: a real daemon with users, real files, and the real unop check."""

import json
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_daemon import Box  # noqa: E402

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "ship"  # the name
#
# [tool.unop.vars]
# team = "ops"   # who gets it
# ///
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx):
    return "done"
'''
CONFIG = '''# The settings of the workflow
[workflow]
name = "ship"  # keep me

[connections.box]
type = "ssh"
base_url = "ssh://deploy@host.example.com"
methods = ["EXEC"]
paths = ["*"]

[webhook]
enabled = true
name = "ship-hook"
secret_ref = "env://HOOK_NAME"
'''
PACK = '[connections.shared]\nbase_url = "https://shared.example.com"\nmethods = ["GET"]\npaths = ["/*"]\n'
POLICY = '''proxy_url = "http://proxy.example.com:3128"
proxy_auth_ref = "env://PROXY_LOGIN"
require_strict_outputs = true
executor = "container"
denied_plugins = ["runner:acp", "trigger:*"]
'''
TOKENS = {name: f"{name}-0123456789-0123456789-0123456789" for name in ("alice", "olaf", "vera")}
NAME = "team/ship/workflow.py"


class Guard(Box):
    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.policy.write_text(POLICY)
        self.folder = self.root / "team/ship"
        (self.root / "team/packs").mkdir(parents=True)
        self.folder.mkdir()
        (self.root / "team/workspace.toml").write_text('denied_plugins = ["connection:redis"]\n')
        (self.root / "team/packs/shared.toml").write_text(PACK)
        (self.folder / "workflow.py").write_text(FLOW)
        (self.folder / "config.toml").write_text(CONFIG)
        self.config.joinpath("daemon.toml").write_text("".join(f'[users.{name}]\ntoken_ref = "env://{name.upper()}"\nrole = "{role}"\n'
                                                              for name, role in (("alice", "admin"), ("olaf", "operator"), ("vera", "viewer"))))
        self.env |= {name.upper(): token for name, token in TOKENS.items()} | {"PROXY_LOGIN": "ann:proxy-s3cret", "HOOK_NAME": "hook-s3cret"}

    def view(self, name: str = NAME, who: str = "vera") -> Any:
        reply = self.send("GET", f"/api/plugins?path={name}", auth=f"Bearer {TOKENS[who]}")
        assert reply.status == 200, reply
        return reply.data

    def row(self, plugin: str) -> Any:
        return next(row for row in self.view()["plugins"] if row["id"] == plugin)

    def toggle(self, who: str = "alice", **body: Any) -> Any:
        return self.send("POST", "/api/plugins/toggle", {"path": NAME, "scope": "workspace", "enabled": False} | body, auth=f"Bearer {TOKENS[who]}")

    def files(self) -> dict[str, bytes]:
        return {str(path): path.read_bytes() for base in (self.root, self.config) for path in base.rglob("*") if path.is_file() and path.suffix in (".toml", ".py")}


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Guard]:
    box = Guard(tmp_path)
    box.start()
    yield box
    box.stop()


def test_the_state_of_each_plugin_and_the_guardrails(box: Guard) -> None:
    found = box.view()
    rows = {row["id"]: row for row in found["plugins"]}
    state = {name: (rows[name]["enabled"], rows[name]["disabled_by"], rows[name]["locked_by"]) for name in ("runner:acp", "trigger:cron", "connection:redis", "connection:ssh")}
    assert state == {"runner:acp": (False, "operator", "operator"), "trigger:cron": (False, "operator", "operator"), "connection:redis": (False, "parent", "parent"), "connection:ssh": (True, None, None)}
    assert rows["connection:ssh"]["used"] and rows["connection:ssh"]["kind"] == "connection" and not rows["connection:postgres"]["used"]
    assert rows["access:users"]["governed"] is False and rows["connection:ssh"]["entrypoint"] in rows["connection:ssh"]["candidates"]
    assert found["guardrails"] == {
        "packs": [], "available_packs": ["../packs/shared.toml"], "webhook": {"enabled": True, "name": "ship-hook", "secret_ref": "env://HOOK_NAME"},
        "operator": {"proxy": "proxy.example.com:3128", "require_strict_outputs": True, "isolated": True}}
    text = json.dumps(found)
    assert "PROXY_LOGIN" not in text and "s3cret" not in text and "proxy_auth" not in text
    everything = box.send("GET", "/api/plugins", auth=f"Bearer {TOKENS['vera']}").data  # without a path: the old answer, with the rules of the operator
    codex = next(item for row in everything for item in row["plugins"] if item["id"] == "runner:acp")
    assert codex["locked_by"] == "operator" and codex["scopes"] == {} and all(isinstance(row["provides"], list) for row in everything)
    assert box.send("GET", "/api/workspaces/default/plugins?path=" + NAME, auth=f"Bearer {TOKENS['vera']}").data == found


def test_a_secret_in_the_wrong_place_is_not_shown(box: Guard) -> None:
    file = box.folder / "config.toml"
    file.write_text(CONFIG.replace("env://HOOK_NAME", "sk-real-value"))
    found = box.view()
    assert found["guardrails"]["webhook"]["secret_ref"] is None and "secret_ref" in found["problem"] and "sk-real-value" not in json.dumps(found)


@pytest.mark.parametrize("scope, name", [("workspace", "config.toml"), ("workflow", "workflow.py")])
def test_a_switch_changes_one_file_and_goes_back(box: Guard, scope: str, name: str) -> None:
    before, file = box.files(), box.folder / name
    reply = box.toggle(scope=scope, plugin="connection:postgres")
    assert reply.status == 200 and reply.data["changed"] and reply.data["problems"] == box.send("GET", f"/api/workflows/plan?path={NAME}", auth=f"Bearer {TOKENS['vera']}").data["problems"]
    now = box.files()
    assert [path for path in now if now[path] != before[path]] == [str(file)] and "accept it in a terminal" in reply.data["message"]
    assert all(line in file.read_text() for line in before[str(file)].decode().splitlines()) and "connection:postgres" in file.read_text()
    row = box.row("connection:postgres")
    assert (row["enabled"], row["disabled_by"], row["locked_by"], row["scopes"][scope]["enabled"]) == (False, scope, None, False)
    checked = subprocess.run([sys.executable, "-m", "unop.cli", "check", str(box.folder / "workflow.py"), "--json"], env=box.env, capture_output=True, text=True, timeout=60)
    assert "postgres" not in json.dumps(json.loads(checked.stdout)["problems"])
    assert box.toggle(scope=scope, plugin="connection:postgres").data["changed"] is False
    assert box.toggle(scope=scope, plugin="connection:postgres", enabled=True).status == 200
    assert box.row("connection:postgres")["enabled"] and tomllib.loads((box.folder / "config.toml").read_text()) == tomllib.loads(CONFIG)
    assert [line for line in file.read_text().splitlines() if line.strip("# ")] == [line for line in before[str(file)].decode().splitlines() if line.strip("# ")]


def test_a_plugin_that_the_workflow_uses(box: Guard) -> None:
    """The person wants it off. The file changes, and the answer has the reason why no run starts."""
    reply = box.toggle(plugin="connection:ssh")
    assert reply.status == 200 and [item for item in reply.data["problems"] if "workspace policy: plugin connection:ssh is disabled" in item]
    run = box.send("POST", "/api/runs", {"path": NAME, "dry_run": True}, auth=f"Bearer {TOKENS['alice']}").data
    assert run["state"] in ("REFUSED", "NOT_ACCEPTED")
    assert box.toggle(plugin="connection:ssh", enabled=True).status == 200 and box.row("connection:ssh")["enabled"]


def test_an_allow_list_and_a_whole_kind(box: Guard) -> None:
    file = box.folder / "config.toml"
    file.write_text('allowed_plugins = [\n  "connection:ssh",  # the server\n]\ndenied_plugins = ["runner:*"]\n' + CONFIG)
    assert box.row("connection:postgres")["disabled_by"] == "workspace"
    assert box.toggle(plugin="connection:postgres", enabled=True).status == 200
    assert tomllib.loads(file.read_text())["allowed_plugins"] == ["connection:ssh", "connection:postgres"] and "# the server" in file.read_text()
    before = box.files()
    assert box.row("runner:openai")["scopes"]["workspace"]["fixed"] == "denied_plugins has runner:*"
    reply = box.toggle(plugin="runner:openai", enabled=True)
    assert reply.status == 409 and "whole kind" in reply.data["error"] and box.files() == before


def test_a_pack(box: Guard) -> None:
    ref = "../packs/shared.toml"
    assert box.toggle(pack=ref, enabled=True).status == 200
    assert box.view()["guardrails"]["packs"] == [{"ref": ref, "scope": "workspace", "local": True}]
    assert box.toggle(pack=ref).status == 200 and tomllib.loads((box.folder / "config.toml").read_text()) == tomllib.loads(CONFIG)
    before = box.files()
    outside = box.root.parent / "outside.toml"
    outside.write_text(PACK)
    (box.root / "team/packs/link.toml").symlink_to(outside)
    for wrong in ("../../../outside.toml", str(outside), "../packs/link.toml", "../packs/absent.toml", "../workspace.toml", "config.toml", "pack:github"):
        assert box.toggle(pack=wrong, enabled=True).status == 404, wrong
    (box.root / "team/packs/bad.toml").write_text(PACK.replace("https://shared", "nothing://shared"))
    reply = box.toggle(pack="../packs/bad.toml", enabled=True)
    assert reply.status == 409 and "no file changed" in reply.data["error"] and "unop-studio-" not in reply.data["error"]
    assert {key: value for key, value in box.files().items() if key in before} == before


def test_only_an_admin_can_switch(box: Guard) -> None:
    before = box.files()
    for who in ("vera", "olaf"):
        for address in ("/api/plugins/toggle", "/api/workspaces/default/plugins/toggle"):
            reply = box.send("POST", address, {"path": NAME, "scope": "workspace", "plugin": "connection:postgres", "enabled": False}, auth=f"Bearer {TOKENS[who]}")
            assert reply.status == 403
    assert box.send("POST", "/api/plugins/toggle", {}, auth="").status == 401 and box.files() == before
    can = {who: box.send("GET", "/api/ui", auth=f"Bearer {token}").data["user"]["can"] for who, token in TOKENS.items()}
    assert "plugins" in can["alice"] and "plugins" not in can["vera"] + can["olaf"]


@pytest.mark.parametrize("body, status, message", [
    ({"plugin": "runner:acp", "enabled": True}, 409, "the operator policy disables runner:acp"), ({"plugin": "trigger:cron", "enabled": True, "scope": "workflow"}, 409, "the operator policy"),
    ({"plugin": "connection:redis", "enabled": True}, 409, "workspace.toml disables"), ({"plugin": "connection:postgres", "scope": "operator"}, 400, "scope must be"),
    ({"plugin": "connection:postgres", "scope": "parent"}, 400, "scope must be"), ({"plugin": "connection:postgres", "path": "../policy.toml"}, 404, "no such workflow"),
    ({"plugin": "connection:postgres", "path": "/etc/passwd"}, 404, "no such workflow"), ({"plugin": "connection:postgres", "enabled": "no"}, 400, "true or false"),
    ({"plugin": "connection:absent"}, 404, "no such plugin"), ({"plugin": 'connection:postgres"]\nx = ["'}, 404, "no such plugin"), ({"plugin": "access:users"}, 400, "belongs to the server"),
    ({}, 400, "give plugin or pack"), ({"plugin": "connection:postgres", "pack": "x.toml"}, 400, "give plugin or pack")])
def test_a_refused_change_writes_nothing(box: Guard, body: Any, status: int, message: str) -> None:
    before = box.files()
    reply = box.toggle(**body)
    assert reply.status == status and message in reply.data["error"] and box.files() == before


def test_a_link_and_a_broken_file_stay(box: Guard) -> None:
    file, other = box.folder / "config.toml", box.root.parent / "other.toml"
    file.rename(other)
    file.symlink_to(other)
    assert box.toggle(plugin="connection:postgres").status == 409 and other.read_text() == CONFIG
    file.unlink()
    assert box.toggle(plugin="connection:postgres").status == 200 and tomllib.loads(file.read_text()) == {"denied_plugins": ["connection:postgres"], "workflow": {"name": "ship"}}  # a new file
    file.write_text(CONFIG + 'unknown_key = "x"\n')
    before = box.files()
    assert box.toggle(plugin="connection:postgres", scope="workflow").status == 409 and box.files() == before


def test_an_empty_workspace_file(box: Guard) -> None:
    (box.root / "team/workspace.toml").write_text("")
    assert box.toggle(plugin="connection:postgres").status == 200
    assert box.toggle(pack="../packs/shared.toml", enabled=True).status == 200 and box.view()["problem"] is None


def test_an_override_is_visible(box: Guard) -> None:
    folder = box.config / "plugins/mine"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["connection:ssh"]\nentrypoint = "my_ssh:CustomSsh"\n')
    row = box.row("connection:ssh")
    assert not row["enabled"] and row["disabled_by"] is None and "two plugins provide connection:ssh" in row["reason"] and len(row["candidates"]) == 2 and not row["overridden"]
    box.policy.write_text(POLICY + '\n[plugin_overrides]\n"connection:ssh" = "my_ssh:CustomSsh"\n')
    row = box.row("connection:ssh")
    assert row["enabled"] and row["overridden"] and row["entrypoint"] == "my_ssh:CustomSsh"


@pytest.mark.parametrize("line", ['denied_plugins = "connection:postgres2"', "denied_plugins = 3", "denied_plugins = {a = 1}", 'packs = "a.toml"', "packs = 3"])
def test_a_list_that_is_no_list_is_an_error_with_an_answer(box: Guard, line: str) -> None:
    (box.folder / "config.toml").write_text(f"{line}\n{CONFIG}")
    before = box.files()
    for body in ({"plugin": "connection:postgres"}, {"plugin": "connection:postgres", "enabled": True}, {"pack": "../packs/shared.toml", "enabled": True}):
        reply = box.toggle(**body)
        assert 400 <= reply.status < 500 and reply.data["error"] and box.files() == before
