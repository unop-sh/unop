"""V01_CONTRACT.md section 3.1."""

import hashlib
from pathlib import Path
from typing import Any

import pytest
from support import Sandbox
from unop import manifest, policy
from unop.contracts import Json, Request, Risk
from unop.policy import Acceptance, Layer, LayerName, decide

ORIGIN = "https://api.example.com"


def layer(name: LayerName, *, top: dict[str, Json] | None = None, **changes: Json) -> Layer:
    connection: dict[str, Json] = {"base_url": ORIGIN, "methods": ["GET", "POST"], "paths": ["/v1/*"],
                                   "secret_ref": "env://TOKEN"}
    data: dict[str, Json] = {"connections": {"api": connection | changes}}
    return Layer(name, data | (top or {}))


def request(op: str = "GET", path: str = "/v1/items", origin: str = ORIGIN, connection: str = "api",
            secret: str | None = "env://TOKEN") -> Request:
    return Request(connection, op, origin + path, {}, secret)


OPERATOR = layer("operator")


def test_read_is_allowed_and_mutation_asks() -> None:
    assert decide([OPERATOR, layer("workflow")], request(), "read").gate == "allow"
    assert decide([OPERATOR, layer("workflow")], request("POST"), "mutate").gate == "ask"


@pytest.mark.parametrize("bad", [
    request("DELETE"), request(path="/admin"), request(path="/v1/../admin"), request(path="/v1/%2e%2e/admin"),
    request(path="/v10/items"), request(origin="https://evil.example"), request(origin="http://api.example.com"),
    request(origin="https://api.example.com:8443"), request(origin="https://api.example.com@evil.example"),
    request(connection="other"), request(secret="env://OTHER"),
], ids=lambda r: f"{r.op} {r.target} {r.connection} {r.secret_ref}")
def test_request_outside_the_operator_layer_is_denied(bad: Request) -> None:
    risk: Risk = "read" if bad.op == "GET" else "mutate"
    assert decide([OPERATOR], bad, risk).gate == "deny"


@pytest.mark.parametrize("name", ["workspace", "workflow", "step", "agent_call"])
def test_inner_layer_cannot_widen(name: LayerName) -> None:
    wide = layer(name, methods=["GET", "POST", "DELETE"], paths=["/*"], gates={"POST": "allow", "DELETE": "allow"})
    assert decide([OPERATOR, wide], request("DELETE"), "mutate").gate == "deny"
    assert decide([OPERATOR, wide], request(path="/admin"), "read").gate == "deny"
    assert decide([OPERATOR, wide], request("POST"), "mutate").gate == "ask"


@pytest.mark.parametrize("name", ["workspace", "workflow", "step", "agent_call"])
def test_each_layer_can_restrict(name: LayerName) -> None:
    assert decide([OPERATOR, layer(name, methods=["GET"])], request("POST"), "mutate").gate == "deny"
    assert decide([OPERATOR, layer(name, gates={"GET": "ask"})], request(), "read").gate == "ask"
    assert decide([OPERATOR, layer(name, gates={"GET": "deny"})], request(), "read").gate == "deny"


def test_only_the_operator_can_lower_a_gate() -> None:
    operator = layer("operator", gates={"POST": "allow"})
    assert decide([operator, layer("workflow")], request("POST"), "mutate").gate == "allow"
    assert decide([operator, layer("workflow", gates={"POST": "ask"})], request("POST"), "mutate").gate == "ask"


def test_no_operator_layer_denies() -> None:
    assert decide([], request(), "read").gate == "deny"
    assert decide([layer("workflow")], request(), "read").gate == "deny"


def test_budgets_take_the_minimum() -> None:
    layers = [layer("operator", top={"budget": {"max_tool_calls": 10, "max_seconds": 60}}),
              layer("workflow", top={"budget": {"max_tool_calls": 99, "max_seconds": 30}})]
    budget = policy.effective_budget(layers)
    assert (budget["max_tool_calls"], budget["max_seconds"]) == (10, 30)


@pytest.mark.parametrize("name", ["operator", "workflow"])
def test_unknown_core_key_denies_and_custom_namespaces_pass(name: LayerName) -> None:
    def gate(top: dict[str, Json], **changes: Json) -> policy.Decision:
        layers = [OPERATOR, layer("workflow")]
        layers[0 if name == "operator" else 1] = layer(name, top=top, **changes)
        return decide(layers, request(), "read")

    assert gate({"custom": {"team": {"x": 1}}, "plugins": {"scheduler": {"cron": "0 2 * * 5"}}}).gate == "allow"
    for decision, key in ((gate({"conections": {}}), "conections"), (gate({}, method=["GET"]), "method")):
        assert decision.gate == "deny"
        assert key in decision.reason


def test_inner_layer_cannot_permit_a_private_network() -> None:
    assert decide([OPERATOR, layer("workflow", allow_private_network=True)], request(), "read").gate == "deny"


def test_operator_path_is_fixed(home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "other"))
    assert list(policy.operator_policy_paths()) == [
        home / ".config/unop/policy.toml", Path("/etc/unop/policy.toml")]


def test_user_and_system_policy_intersect(tmp_path: Path) -> None:
    text = '[connections.api]\nbase_url = "https://api.example.com"\nmethods = {}\npaths = ["/v1/*"]\nsecret_ref = "env://TOKEN"\n'
    user, system = tmp_path / "user.toml", tmp_path / "system.toml"
    user.write_text(text.format('["GET", "POST"]'))
    assert len(policy.load_operator_layers([user, system])) == 1
    system.write_text(text.format('["GET"]'))
    layers = policy.load_operator_layers([user, system])
    assert decide(layers, request(), "read").gate == "allow"
    assert decide(layers, request("POST"), "mutate").gate == "deny"


def test_acceptance_binds_path_manifest_and_code(home: Path) -> None:
    accepted = Acceptance(Path("/w/workflow.py"), "m1", "c1")
    assert not policy.is_accepted(accepted)
    policy.accept(accepted)
    assert policy.is_accepted(accepted)
    changes: list[dict[str, Any]] = [{"workflow_path": Path("/w/b.py")}, {"manifest_digest": "m2"}, {"code_digest": "c2"}]
    for change in changes:
        assert not policy.is_accepted(accepted._replace(**change))


def test_digest_is_domain_separated_jcs() -> None:
    def expected(tag: str, jcs: str) -> str:
        return hashlib.sha256(f"unop/v1/{tag}\0{jcs}".encode()).hexdigest()

    assert manifest.digest("fp", {"b": 1.0, "a": "é"}) == expected("fp", '{"a":"é","b":1}')
    assert manifest.digest("key", {"\ue000": 1, "😀": 2}) == expected("key", '{"😀":2,"\ue000":1}')
    with pytest.raises(ValueError):
        manifest.digest("fp", float("nan"))


def test_manifest_is_static_and_passes_custom_tables(tmp_path: Path) -> None:
    path = tmp_path / "workflow.py"
    text = ('# /// script\n# dependencies = ["unop"]\n# [tool.unop]\n# name = "sample"\n# [tool.unop.custom.team]\n'
            '# x = 1\n# [tool.unop.plugins.scheduler]\n# cron = "0 2 * * 5"\n# ///\n'
            f'open({str(tmp_path / "executed")!r}, "w")\n')
    path.write_text(text)
    first = manifest.load(path)
    assert not (tmp_path / "executed").exists()
    assert (first.name, first.data["custom"], first.data["plugins"]) == (
        "sample", {"team": {"x": 1}}, {"scheduler": {"cron": "0 2 * * 5"}})
    path.write_text(text + "# edit\n")
    edited = manifest.load(path)
    assert edited.manifest_digest == first.manifest_digest
    assert edited.code_digest != first.code_digest


STEP = '@wf.step("create_one")\nasync def create_one(ctx):\n    await create(ctx, "a")\n'


def test_first_run_without_terminal_exits_77(sandbox: Sandbox) -> None:
    sandbox.policy.unlink()
    marker = sandbox.work / "executed"
    sandbox.write(f'open({str(marker)!r}, "w")\n' + STEP, accept=False)
    result = sandbox.run()
    assert result.code == 77
    assert sandbox.api.url in result.out + result.err
    assert not marker.exists()


def test_code_edit_needs_new_acceptance(sandbox: Sandbox) -> None:
    sandbox.policy.unlink()
    sandbox.write(STEP)
    sandbox.workflow.write_text(sandbox.workflow.read_text() + "# edit\n")
    assert sandbox.run().code == 77
    assert sandbox.api.hits == []


def test_workspace_file_cannot_replace_operator_policy(sandbox: Sandbox) -> None:
    sandbox.allow(methods='"GET"')
    planted = sandbox.work / ".config/unop/policy.toml"
    planted.parent.mkdir(parents=True)
    planted.write_text(sandbox.policy.read_text().replace('["GET"]', '["GET", "POST"]').replace('"ask"', '"allow"'))
    sandbox.write(STEP)
    assert sandbox.run().code not in (0, 75)
    assert sandbox.api.applied == []


def test_author_labels_cannot_skip_approval(sandbox: Sandbox) -> None:
    sandbox.write(STEP, extra='# gates = { POST = "allow" }\n')
    assert sandbox.run().code == 75
    assert sandbox.api.applied == []


def test_generated_program_cannot_mutate(sandbox: Sandbox) -> None:
    sandbox.write('''import pathlib, runners
wf = Workflow(runner=runners.ProgramRunner())
@wf.tool(risk="mutate", irreversible=True)
async def create_item(ctx, name):
    pathlib.Path("mutated").touch()
@wf.step("agent_step")
async def agent_step(ctx):
    assert await ctx.agent.run("go", output_type=str, tools=["create_item"]) == "refused"
''')
    assert sandbox.run().code == 0
    assert not (sandbox.work / "mutated").exists()
