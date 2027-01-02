"""Connection packs: loading, aliases, limits, and what 'unop check' shows. A pack must never add authority."""

import json
import os
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from support import Result, Sandbox
from unop import packs, policy, runtime
from unop.manifest import Manifest, ManifestError, load
from unop.schema import Connection, UsedConnection, json_schema

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
{inline}# ///
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx):
    return (await ctx.request("{name}", "GET", "/v1/x")).body
'''
PACK = '''[connections.tickets]
base_url = "https://api.example.com"
methods = ["GET", "POST"]
paths = ["/v1/*"]
secret_ref = "env://TICKETS_TOKEN"
expect_content_type = "application/json"
headers = {{ X-Api-Version = "{version}", X-Team = "ops" }}
gates = {{ POST = "deny" }}
'''
CONFIG = '[workflow]\nname = "flow"\n'
PIN = '[connections.pinned]\nuse = "tickets"\nheaders = { x-api-version = "1" }\n'


class Space:
    """A workspace with one shared pack and two workflows."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.put("workspace.toml", "")
        self.put("packs/shared.toml", PACK.format(version="2"))
        for name in ("one", "two"):
            self.flow(name)

    def put(self, name: str, text: str) -> Path:
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        return file

    def flow(self, folder: str, config: str = "", packs: str = '["../../packs/shared.toml"]', name: str = "tickets", inline: str = "") -> Path:
        self.put(f"flows/{folder}/config.toml", (f"packs = {packs}\n" if packs else "") + CONFIG + config)
        return self.put(f"flows/{folder}/workflow.py", FLOW.format(name=name, inline=inline))

    def load(self, folder: str = "one") -> Manifest:
        return load(self.root / "flows" / folder / "workflow.py")

    def refuse(self, text: str, folder: str = "one") -> None:
        with pytest.raises(ManifestError, match=text):
            self.load(folder)


@pytest.fixture
def space(tmp_path: Path) -> Space:
    return Space(tmp_path / "space")


def connections(manifest: Manifest) -> Any:
    return manifest.data["connections"]


def verdict(manifest: Manifest, name: str, operator: str = "", op: str = "GET", target: str = "https://api.example.com/v1/x") -> policy.Decision:
    """The decision with the operator files, the accepted manifest, and the layers of the author."""
    import tomllib
    files = [policy.Layer("operator", tomllib.loads(operator))] if operator else []
    layers = [*files, policy.accepted_layer(files, manifest.data), *runtime.authored(manifest)]
    request = policy.Request(name, op, target, {}, connections(manifest)[name].get("secret_ref"))
    return policy.decide(layers, request, "read" if op == "GET" else "mutate")


# Loading and overrides.


def test_two_workflows_share_a_pack_and_one_pins_a_version(space: Space) -> None:
    space.flow("two", PIN, name="pinned")
    one, two = space.load(), space.load("two")
    assert connections(one)["tickets"]["headers"] == {"X-Api-Version": "2", "X-Team": "ops"}
    assert connections(two)["pinned"] == connections(one)["tickets"] | {"headers": {"X-Team": "ops", "x-api-version": "1"}}
    space.put("packs/shared.toml", PACK.format(version="3"))
    assert connections(space.load())["tickets"]["headers"]["X-Api-Version"] == "3"
    assert connections(space.load("two"))["pinned"]["headers"] == {"X-Team": "ops", "x-api-version": "1"}


def test_an_alias_keeps_the_other_keys_and_the_strict_gates(space: Space) -> None:
    space.flow("one", '[connections.tickets]\nuse = "tickets"\nbase_url = "https://other.example.com"\ngates = { GET = "ask" }\n')
    row = connections(space.load())["tickets"]
    assert row["base_url"] == "https://other.example.com" and row["secret_ref"] == "env://TICKETS_TOKEN"
    assert row["gates"] == {"POST": "deny", "GET": "ask"} and "use" not in row


def test_a_pack_works_in_the_inline_manifest_and_in_the_workspace_file(space: Space) -> None:
    space.flow("one", packs="", inline='# [tool.unop]\n# packs = ["../../packs/shared.toml"]\n')
    assert "tickets" in connections(space.load())
    space.put("workspace.toml", 'packs = ["packs/shared.toml"]\n')
    space.flow("one", packs="")
    manifest = space.load()
    assert "tickets" in connections(manifest) and verdict(manifest, "tickets").gate == "allow"


def test_a_pack_can_name_a_pack(space: Space) -> None:
    space.put("packs/team/now.toml", 'packs = ["../shared.toml"]\n[connections.desk]\nuse = "tickets"\npaths = ["/v1/desk"]\n')
    space.flow("one", packs='["../../packs/team/now.toml", "../../packs/shared.toml"]')
    manifest = space.load()
    assert connections(manifest)["desk"]["paths"] == ["/v1/desk"] and connections(manifest)["tickets"]["paths"] == ["/v1/*"]
    assert [pack.file and pack.file.name for pack in manifest.packs] == ["shared.toml", "now.toml"]


@pytest.mark.parametrize(("config", "text"), [
    ('[connections.tickets]\nbase_url = "https://x.example.com"\nmethods = ["GET"]\npaths = ["/"]\n', 'a pack also has connection tickets. Write use = "tickets"'),
    ('[connections.a]\nuse = "nothing"\n', "no pack has connection nothing. The packs have: tickets"),
    ('[connections.a]\nuse = 3\n', "no pack has connection 3"),
])
def test_a_wrong_use_is_an_error(space: Space, config: str, text: str) -> None:
    space.flow("one", config)
    space.refuse(text)


def test_use_without_a_pack_is_an_error(space: Space) -> None:
    space.flow("one", '[connections.a]\nuse = "tickets"\n', packs="")
    space.refuse("The packs have: nothing")


def test_two_packs_with_different_connections_of_one_name_are_an_error(space: Space) -> None:
    space.put("packs/b.toml", PACK.format(version="9"))
    space.flow("one", packs='["../../packs/shared.toml", "../../packs/b.toml"]')
    space.refuse("two packs have a different connection tickets")


# Files.


def test_a_pack_must_stay_in_the_workspace(space: Space) -> None:
    secret = space.root.parent / "outside.toml"
    secret.write_text(PACK.format(version="1"))
    space.root.joinpath("packs/link.toml").symlink_to(secret)
    for ref in ("../../../outside.toml", str(secret), "../../packs/link.toml", "../../packs/../../outside.toml"):
        space.flow("one", packs=json.dumps([ref]))
        space.refuse("must be a .toml file below")
    space.put("packs/inner.toml", 'packs = ["../../outside.toml"]\n')
    space.flow("one", packs='["../../packs/inner.toml"]')
    space.refuse("must be a .toml file below")


def test_without_a_workspace_file_the_directory_of_the_workflow_is_the_limit(space: Space) -> None:
    (space.root / "workspace.toml").unlink()
    space.refuse("must be a .toml file below")
    space.put("flows/one/near.toml", PACK.format(version="2"))
    space.flow("one", packs='["near.toml"]')
    assert "tickets" in connections(space.load())


@pytest.mark.parametrize(("ref", "text"), [("../../packs/none.toml", "there is no pack"), ("../../packs", "must be a .toml file"), ("../../workspace.toml/x.toml", "there is no pack"),
                                         ("pack:none", "no installed plugin provides pack:none")])
def test_an_absent_pack_is_an_error(space: Space, ref: str, text: str) -> None:
    space.flow("one", packs=json.dumps([ref]))
    space.refuse(text)


@pytest.mark.parametrize("value", ['"packs/shared.toml"', "[1]", "{}"])
def test_packs_must_be_a_list_of_names(space: Space, value: str) -> None:
    space.flow("one", packs=value)
    space.refuse("packs is not a list of names")


def test_a_cycle_is_an_error_and_a_shared_pack_is_not(space: Space) -> None:
    space.put("packs/a.toml", 'packs = ["b.toml"]\n')
    space.put("packs/b.toml", 'packs = ["a.toml"]\n')
    space.flow("one", packs='["../../packs/a.toml"]')
    space.refuse("pack a.toml makes a cycle")
    space.put("packs/a.toml", 'packs = ["a.toml"]\n')
    space.refuse("makes a cycle")
    space.put("packs/a.toml", 'packs = ["b.toml", "shared.toml"]\n')
    space.put("packs/b.toml", 'packs = ["shared.toml"]\n')
    assert "tickets" in connections(space.load())


def test_many_levels_of_shared_packs_are_read_one_time(space: Space) -> None:
    space.put("packs/p0.toml", PACK.format(version="2"))
    for number in range(1, 40):  # without a memory, this is 2**39 reads
        space.put(f"packs/p{number}.toml", f'packs = ["p{number - 1}.toml", "../packs/p{number - 1}.toml"]\n')
    space.flow("one", packs='["../../packs/p39.toml"]')
    assert "tickets" in connections(space.load())


@pytest.mark.parametrize("text", ["[plugins.x]\na = 1\n", 'tools = ["x"]\n', "[limits]\napproval_ttl_s = 1\n", "[[hooks]]\non = 'run.start'\ncommand = ['id']\n"])
def test_a_pack_has_only_connections(space: Space, text: str) -> None:
    space.put("packs/shared.toml", text)
    space.refuse("is not permitted here")


@pytest.mark.parametrize("text", ["[connections]\ntickets = 1\n", "connections = 1\n", "not toml"])
def test_a_wrong_pack_is_an_error(space: Space, text: str) -> None:
    space.put("packs/shared.toml", text)
    space.refuse("shared.toml")


# Authority.


def test_operator_only_keys_of_a_pack_are_removed_and_shown(space: Space) -> None:
    space.put("packs/shared.toml", PACK.format(version="2") + "allow_private_network = true\nallow_insecure_http = true\nallow_insecure_tls = true\ntls = { verify = false }\n")
    manifest = space.load()
    keys = {"allow_private_network", "allow_insecure_http", "allow_insecure_tls", "tls"}
    assert not keys & connections(manifest)["tickets"].keys()
    assert {key.removeprefix("tickets.") for key in manifest.packs[0].ignored} == keys
    layers = [policy.accepted_layer([], manifest.data), *runtime.authored(manifest)]
    assert policy.invalid(layers) is None and not policy.allows(layers, "tickets", "allow_private_network")


def test_an_override_cannot_have_an_operator_only_key(space: Space) -> None:
    space.flow("one", '[connections.tickets]\nuse = "tickets"\nallow_private_network = true\n')
    assert "allow_private_network" in (policy.invalid(runtime.authored(space.load())) or "")


OPERATOR = '[connections.tickets]\nbase_url = "https://api.example.com"\nmethods = ["GET"]\npaths = ["/v1/*"]\nsecret_ref = "env://TICKETS_TOKEN"\n'
SAME = 'headers = { x-api-version = "2", X-Team = "ops" }\n'


def test_a_pack_cannot_widen_the_operator_policy(space: Space) -> None:
    manifest = space.load()
    assert verdict(manifest, "tickets", OPERATOR + SAME).gate == "allow"
    assert "method POST is not permitted" in verdict(manifest, "tickets", OPERATOR + SAME, "POST").reason
    assert "origin is not permitted" in verdict(manifest, "tickets", (OPERATOR + SAME).replace("api.", "own.")).reason
    space.flow("one", PIN)
    assert "operator policy: no connection pinned" in verdict(space.load(), "pinned", OPERATOR + SAME).reason


def test_an_operator_rule_must_have_each_header(space: Space) -> None:
    manifest = space.load()
    assert "header x-api-version is not permitted" in verdict(manifest, "tickets", OPERATOR).reason
    assert "different value in headers" in verdict(manifest, "tickets", OPERATOR + SAME.replace('"2"', '"1"')).reason
    space.put("packs/shared.toml", PACK.format(version="2").replace("headers", "# headers"))
    assert verdict(space.load(), "tickets", OPERATOR + SAME).gate == "allow"  # the operator can add a header


def test_the_workspace_file_stays_the_limit_of_an_alias(space: Space) -> None:
    space.put("workspace.toml", 'packs = ["packs/shared.toml"]\n')
    space.flow("one", PIN + '[connections.wide]\nuse = "tickets"\npaths = ["/*"]\n[connections.away]\nuse = "tickets"\nbase_url = "https://other.example.com"\n', packs="")
    manifest = space.load()
    assert verdict(manifest, "pinned").gate == "allow" and verdict(manifest, "tickets").gate == "allow"
    assert "parent policy: path /admin is not permitted" in verdict(manifest, "wide", target="https://api.example.com/admin").reason
    assert "parent policy: connection away: origin is not permitted" in verdict(manifest, "away", target="https://other.example.com/v1/x").reason


def test_an_empty_block_of_the_workspace_still_permits_nothing(space: Space) -> None:
    space.put("workspace.toml", "[connections]\n")
    space.flow("one", PIN)
    assert "parent policy: no connection" in verdict(space.load(), "pinned").reason


def test_a_file_without_packs_does_not_change(space: Space) -> None:
    """The digest of an accepted workflow stays the same."""
    data = {"connections": {"api": {"base_url": "https://api.example.com", "headers_of_a_future_version": 1}}, "vars": {"a": 1}}
    assert packs.expand([("config.toml", space.root, data), ("workflow.py", space.root, {})], space.root) == ([data, {}], [], [])


def test_a_changed_pack_needs_a_new_acceptance(space: Space) -> None:
    before = space.load()
    policy_file = space.root / "packs/shared.toml"
    policy_file.write_text(policy_file.read_text() + "# a comment\n")
    after = space.load()
    assert before.code_digest == after.code_digest and before.manifest_digest != after.manifest_digest


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no owner here")
def test_a_pack_of_a_different_owner_is_refused(space: Space, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = os.getuid()
    (space.root / "workspace.toml").unlink()
    space.put("flows/one/near.toml", PACK.format(version="2"))
    space.flow("one", packs='["near.toml"]')
    monkeypatch.setattr(os, "getuid", lambda: mine + 1)
    space.refuse("has a different owner")


# Fixed headers.


@pytest.mark.parametrize("headers", [{"Authorization": "x"}, {"cookie": "x"}, {"Host": "x"}, {"Accept": "x"}, {"X-HTTP-Method-Override": "DELETE"}, {"X-Original-URL": "/admin"},
                                     {"X-Rewrite-Url": "/a"}, {"X-Key": "env://KEY"}, {"X-Key": "vault://kv/a#b"}, {"X-A": "a\r\nX-B: b"}, {"X A": "b"}, {"X-A": ""},
                                     {"X-A": "1", "x-a": "2"}])
def test_a_header_with_a_secret_or_an_effect_is_refused(headers: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Connection(base_url="https://api.example.com", methods=["GET"], paths=["/"], headers=headers)


def test_a_header_is_not_the_secret_header_and_only_for_http() -> None:
    with pytest.raises(ValueError, match="same name"):
        Connection(base_url="https://api.example.com", methods=["GET"], paths=["/"], secret_header="X-Key", headers={"x-key": "1"})
    with pytest.raises(ValueError, match="only for type http"):
        Connection(type="ssh", base_url="ssh://host", methods=["EXEC"], paths=["*"], headers={"X-A": "1"})


def test_the_schema_has_use_and_packs() -> None:
    text = json.dumps(json_schema("config"))
    assert '"use"' in text and '"packs"' in text and '"headers"' in text
    UsedConnection.model_validate({"use": "tickets", "paths": ["/v1/a"]})


# The command line, with a real server.


@pytest.fixture
def seen(sandbox: Sandbox) -> Iterator[list[dict[str, str]]]:
    found: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do_GET(self) -> None:
            found.append({name.lower(): value for name, value in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    sandbox.api.url = f"http://127.0.0.1:{http.server_port}"
    yield found
    http.shutdown()
    http.server_close()


def write(box: Sandbox, config: str = "", name: str = "tickets", pack: str = "") -> None:
    box.work.joinpath("team.toml").write_text(pack or PACK.format(version="2").replace("https://api.example.com", box.api.url).replace("TICKETS_TOKEN", "UNOP_TEST_TOKEN"))
    box.work.joinpath("config.toml").write_text('packs = ["team.toml"]\n' + CONFIG + config)
    box.workflow.write_text(FLOW.format(name=name, inline=""))


def permit(box: Sandbox, *names: str, version: str = "2") -> None:
    box.policy.write_text("".join(f'[connections.{name}]\nbase_url = "{box.api.url}"\nmethods = ["GET"]\npaths = ["/v1/*"]\nsecret_ref = "env://UNOP_TEST_TOKEN"\n'
                                  f'allow_private_network = true\nheaders = {{ X-Api-Version = "{version}", X-Team = "ops" }}\n' for name in names))


def test_the_headers_arrive_and_the_plan_shows_the_pack(sandbox: Sandbox, seen: list[dict[str, str]]) -> None:
    write(sandbox, PIN, "pinned")
    permit(sandbox, "tickets", "pinned", version="1")
    checked = sandbox.cli("check", "workflow.py")
    assert "Connection packs" in checked.out and "team.toml" in checked.out and "x-api-version: 1" in checked.out, checked
    assert "pinned is tickets of a pack, with its own headers (config.toml)" in checked.out and "env://UNOP_TEST_TOKEN" in checked.out
    result = sandbox.run()
    assert result.json["state"] == "SUCCEEDED", result
    assert seen[0]["x-api-version"] == "1" and seen[0]["x-team"] == "ops" and seen[0]["authorization"].startswith("Bearer ")
    built = sandbox.cli("check", "workflow.py", "--json").json
    assert built["packs"][0]["connections"] == ["tickets"] and set(built["connections"]) == {"tickets", "pinned"}


def test_a_changed_pack_does_not_run(sandbox: Sandbox, seen: list[dict[str, str]]) -> None:
    sandbox.policy.unlink()
    write(sandbox)
    assert sandbox.run().code == 77
    sandbox.accept()
    started = sandbox.run()
    assert started.code == 1 and "non-public address" in started.out + started.err  # it starts, and then the private address is refused
    text = sandbox.work.joinpath("team.toml").read_text()
    sandbox.work.joinpath("team.toml").write_text(text.replace('["/v1/*"]', '["/*"]'))
    result: Result = sandbox.run()
    assert result.code == 77 and not seen


def test_check_warns_of_ignored_keys_and_refuses_a_placeholder(sandbox: Sandbox) -> None:
    write(sandbox, pack=PACK.format(version="2").replace("api.example.com", "{instance}.example.com") + "allow_private_network = true\n")
    result = sandbox.cli("check", "workflow.py")
    assert result.code == 1 and "has a placeholder" in result.out + result.err and "unop ignores tickets.allow_private_network" in result.out


def test_a_plugin_can_provide_a_pack(sandbox: Sandbox) -> None:
    folder = sandbox.home / ".config/unop/plugins/demo"
    folder.mkdir(parents=True)
    folder.joinpath("plugin.toml").write_text('[plugin]\nprovides = ["pack:demo", "pack:bad"]\nentrypoint = "demo_pack:give"\n')
    folder.joinpath("demo_pack.py").write_text('def give():\n    return {"connections": {"tickets": {"base_url": "https://api.example.com", "methods": ["GET"], "paths": ["/v1/*"], "tls": True}}}\n')
    sandbox.policy.unlink()
    write(sandbox)
    sandbox.work.joinpath("config.toml").write_text('packs = ["pack:demo"]\n' + CONFIG)
    result = sandbox.cli("check", "workflow.py")
    assert result.code == 0 and "pack:demo" in result.out and "unop ignores tickets.tls" in result.out, result
    folder.joinpath("demo_pack.py").write_text('def give():\n    return {"packs": ["team.toml"]}\n')
    assert "can name only packs of plugins" in sandbox.cli("check", "workflow.py").err
