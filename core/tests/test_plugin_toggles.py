"""allowed_plugins, denied_plugins, and [plugin_overrides], with the real command and a plugin that shows if it was imported."""

import sys
from pathlib import Path
from typing import Any

import pytest
from support import Result, Sandbox
from unop import manifest, plugins, policy, retention

FLOW = '''
@wf.step("send")
async def send(ctx):
    return (await ctx.request("probe", "SEND", "/x", irreversible=True)).body


@wf.main
async def main(ctx):
    return await send(ctx)
'''
CONNECTION = '''[workflow]
name = "probe"

[connections.probe]
type = "{type}"
base_url = "probe://host"
methods = ["SEND"]
paths = ["*"]
'''
PLUGIN = '''from pathlib import Path
Path({mark!r}).touch()
from unop.contracts import Response


class {name}:
    idempotent = True

    def canonicalize(self, raw):
        return raw

    def classify(self, req):
        return "read"

    async def send(self, req, secret, external_key, timeout_s):
        return Response("", "applied", None, "{name}")
'''


class Box:
    """A sandbox with local plugins that leave a file when somebody imports them."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox, self.config = sandbox, sandbox.home / ".config/unop"
        self.settings = sandbox.workflow.with_name("config.toml")
        self.rules("")
        self.plugin("one", "connection:probe", "probe_one", "One")

    def rules(self, text: str) -> None:
        self.sandbox.policy.write_text(text + '\n[connections.probe]\ntype = "probe"\nbase_url = "probe://host"\nmethods = ["SEND"]\npaths = ["*"]\n')

    def plugin(self, folder: str, provides: str, module: str, name: str) -> None:
        path = self.config / "plugins" / folder
        path.mkdir(parents=True)
        (path / "plugin.toml").write_text(f'[plugin]\nprovides = ["{provides}"]\nentrypoint = "{module}:{name}"\n')
        (path / f"{module}.py").write_text(PLUGIN.format(mark=str(self.sandbox.home / f"imported-{name}"), name=name))

    def write(self, config: str = "", inline: str = "") -> None:
        self.settings.write_text(config + "\n" + CONNECTION.format(type="probe"))
        text = '# /// script\n# requires-python = ">=3.12"\n# dependencies = ["unop"]\n# [tool.unop]\n' + "".join(f"# {line}\n" for line in inline.splitlines())
        self.sandbox.workflow.write_text(text + "# ///\nfrom unop import Workflow\nwf = Workflow()\n" + FLOW)

    def imported(self) -> set[str]:
        found = {path.name.removeprefix("imported-") for path in self.sandbox.home.glob("imported-*")}
        for path in self.sandbox.home.glob("imported-*"):
            path.unlink()
        return found

    def check(self) -> Result:
        return self.sandbox.cli("check", str(self.sandbox.workflow), "--json")


@pytest.fixture
def box(sandbox: Sandbox) -> Box:
    return Box(sandbox)


@pytest.mark.parametrize("rules, plugin, enabled", [
    ({}, "connection:ssh", True), ({"denied_plugins": []}, "connection:ssh", True), ({"allowed_plugins": []}, "connection:ssh", False),
    ({"denied_plugins": ["connection:ssh"]}, "connection:ssh", False), ({"denied_plugins": ["connection:ssh"]}, "connection:ssh-2", True),
    ({"denied_plugins": ["connection:*"]}, "connection:ssh", False), ({"denied_plugins": ["connection:*"]}, "runner:ssh", True),
    ({"allowed_plugins": ["runner:openai-compat"]}, "runner:openai-compat", True), ({"allowed_plugins": ["runner:openai-compat"]}, "runner:openai", False),
    ({"allowed_plugins": ["secret:*"]}, "secret:vault", True), ({"allowed_plugins": ["secret:*"]}, "events:otel", False),
    ({"allowed_plugins": ["connection:*"], "denied_plugins": ["connection:ssh"]}, "connection:ssh", False),
    ({"denied_plugins": ["isolation:*"]}, "executor:container", False), ({"denied_plugins": ["isolation:container"]}, "executor:container", False),
    ({"allowed_plugins": []}, "access:users", True)])  # a server loads this one, thus the sign-in stays
def test_exact_ids_and_kinds(rules: dict[str, Any], plugin: str, enabled: bool) -> None:
    problem = policy.plugin_problem([policy.Layer("workspace", rules)], plugin)
    assert (problem is None) is enabled
    assert enabled or problem and problem.startswith("workspace policy: ") and plugin in problem


@pytest.mark.parametrize("scope", ["operator", "parent", "workspace", "workflow"])
@pytest.mark.parametrize("rule", ['denied_plugins = ["connection:probe"]', 'denied_plugins = ["connection:*"]', 'allowed_plugins = ["runner:*"]'])
def test_no_layer_gives_a_plugin_back(box: Box, scope: str, rule: str) -> None:
    """Each other layer allows it. The excluded plugin is not imported by check, run, dry run, and accept."""
    allow = 'allowed_plugins = ["connection:probe"]'
    text = {name: rule if name == scope else allow for name in ("operator", "parent", "workspace", "workflow")}
    box.rules(text["operator"])
    (box.sandbox.work / "workspace.toml").write_text(text["parent"])
    box.write(text["workspace"], text["workflow"])
    message = f"{scope} policy: plugin connection:probe is disabled"
    checked = box.check()
    assert checked.code == 1 and len([item for item in checked.json["problems"] if message in item]) == 1
    assert not [item for item in checked.json["warnings"] if "a real run needs a plugin" in item]
    for extra in ((), ("--dry-run",)):
        done = box.sandbox.cli("run", str(box.sandbox.workflow), *extra)
        assert done.code == 1 and message in done.err and "Traceback" not in done.err
    box.sandbox.cli("check", str(box.sandbox.workflow), "--accept")
    assert box.imported() == set()


def test_without_the_keys_nothing_changes(box: Box) -> None:
    box.write()
    checked = box.check()
    assert checked.code == 0 and checked.json["overrides"] == [] and box.imported() == {"One"}
    done = box.sandbox.cli("run", str(box.sandbox.workflow), "--json")
    assert done.json["output"] == "One" and done.json["state"] == "SUCCEEDED"


def test_a_plugin_that_starts_a_plugin_keeps_the_rules(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    """The router loads other runners. The workspace excludes one of them."""
    monkeypatch.setenv("HOME", str(box.sandbox.home))
    monkeypatch.setattr(sys, "path", [*sys.path])
    folder = box.config / "plugins/outer"
    folder.mkdir()
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["runner:outer"]\nentrypoint = "outer_probe:Outer"\n')
    (folder / "outer_probe.py").write_text('from unop import plugins\n\nclass Outer:\n    def __init__(self):\n        plugins.load("connection:probe")\n')
    layers = [policy.Layer("operator", {}), policy.Layer("workspace", {"denied_plugins": ["connection:probe"]})]
    with pytest.raises(plugins.PluginError, match="workspace policy: plugin connection:probe is disabled"):
        plugins.start("runner", "outer", layers)
    assert box.imported() == set()
    plugins.start("runner", "outer", layers[:1])
    assert box.imported() == {"One"}


def test_a_caller_without_layers_gets_the_rules_of_the_operator(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(box.sandbox.home))
    box.rules('denied_plugins = ["connection:probe"]')
    with pytest.raises(plugins.PluginError, match="operator policy: plugin connection:probe is disabled"):
        plugins.load("connection:probe")
    assert box.imported() == set()


def test_a_pack_of_a_plugin_and_a_subflow(box: Box) -> None:
    """load() of the manifest imports a pack, thus before the plan. The rules of the outer workflow count for its subflow."""
    folder = box.config / "plugins/pack"
    folder.mkdir()
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["pack:probe"]\nentrypoint = "probe_pack:pack"\n')
    (folder / "probe_pack.py").write_text(f'from pathlib import Path\nPath({str(box.sandbox.home / "imported-pack")!r}).touch()\n\ndef pack():\n    return {{"connections": {{}}}}\n')
    box.write('packs = ["pack:probe"]')
    assert box.check().code == 0 and "pack" in box.imported()
    box.write('packs = ["pack:probe"]\ndenied_plugins = ["pack:*"]')
    done = box.check()
    assert done.code == 1 and "workspace policy: plugin pack:probe is disabled" in done.err and box.imported() == set()
    inner = box.sandbox.work / "inner"
    inner.mkdir()
    (inner / "workflow.py").write_text('# /// script\n# requires-python = ">=3.12"\n# [tool.unop]\n# packs = ["pack:probe"]\n# ///\nfrom unop import Workflow\nwf = Workflow()\n')
    box.write('denied_plugins = ["pack:*"]', 'subflows = { inner = "inner/workflow.py" }')
    done = box.check()
    assert done.code == 1 and "plugin pack:probe is disabled" in done.err and box.imported() == set()


def test_a_reader_of_agent_folders(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server reads many workflows, thus the error must be the one of a manifest."""
    folder = box.config / "plugins/reader"
    folder.mkdir()
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["folder:probe"]\nentrypoint = "folder_probe:Reader"\n')
    (folder / "folder_probe.py").write_text(f"from pathlib import Path\nPath({str(box.sandbox.home / 'imported-reader')!r}).touch()\n")
    (box.sandbox.work / ".agents").mkdir()
    (box.sandbox.work / ".agents/x.md").write_text("x")
    box.write('denied_plugins = ["folder:*"]')
    monkeypatch.setenv("HOME", str(box.sandbox.home))
    monkeypatch.setattr(plugins, "candidates", lambda found=plugins.candidates: {name: points for name, points in found().items() if name in ("folder:probe", "connection:probe")})
    with pytest.raises(manifest.ManifestError, match="workspace policy: plugin folder:probe is disabled"):
        manifest.load(box.sandbox.workflow)
    assert box.imported() == set()


@pytest.mark.parametrize("key", ["allowed_plugins", "denied_plugins"])
@pytest.mark.parametrize("value, message", [
    ('["ssh"]', "'ssh' is not a plugin. Write KIND:NAME"), ('["*"]', "is not a plugin"), ('["connection:s*"]', "is not a plugin"), ('["connection:"]', "is not a plugin"),
    ('["conection:ssh"]', "there is no kind conection"), ('["connection:ssh\\n"]', "is not a plugin"), ('"connection:ssh"', "valid list"), ("[1]", "valid string")])
def test_a_wrong_pattern_is_an_error(box: Box, key: str, value: str, message: str) -> None:
    box.write(f"{key} = {value}")
    done = box.check()
    assert done.code == 1 and "config.toml: " in done.err and key in done.err and message in done.err
    box.write()
    box.rules(f"{key} = {value}")
    done = box.sandbox.cli("run", str(box.sandbox.workflow))
    assert done.code == 1 and "operator policy: " in done.err and message in done.err and box.imported() == set()


def test_a_disabled_codec_does_not_stop_a_different_one(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(box.sandbox.home))
    monkeypatch.setattr(sys, "path", [*sys.path])
    for name in ("aa", "bb"):
        folder = box.config / "plugins" / name
        folder.mkdir()
        (folder / "plugin.toml").write_text(f'[plugin]\nprovides = ["compress:{name}"]\nentrypoint = "codec_{name}:Codec"\n')
        (folder / f"codec_{name}.py").write_text(f'class Codec:\n    suffix = ".{name}"\n')
    box.rules('denied_plugins = ["compress:aa"]')
    assert retention.codec_of(Path("x.ndjson.bb")).suffix == ".bb"
    with pytest.raises(retention.RetentionError, match="no codec reads"):
        retention.codec_of(Path("x.ndjson.aa"))


def test_a_part_of_unop_is_not_a_plugin() -> None:
    problem = policy.plugin_problem([policy.Layer("workspace", {"denied_plugins": ["connection:http"]})], "connection:ssh")
    assert problem and "is a part of unop and not a plugin" in problem


def test_the_schemas_have_the_keys(sandbox: Sandbox) -> None:
    config, operator = (sandbox.cli("schema", name).json["properties"] for name in ("config", "policy"))
    assert {"allowed_plugins", "denied_plugins"} <= config.keys() & operator.keys()
    assert "plugin_overrides" in operator and "plugin_overrides" not in config


def test_an_override_selects_one_of_two_plugins(box: Box) -> None:
    box.plugin("two", "connection:probe", "probe_two", "Two")
    box.write()
    done = box.sandbox.cli("run", str(box.sandbox.workflow))
    assert done.code == 1 and "two plugins provide connection:probe: probe_one:One and probe_two:Two" in done.err and "[plugin_overrides]" in done.err
    checked = box.check()
    assert checked.code == 1 and "two plugins provide connection:probe" in checked.json["problems"][0] and box.imported() == set()
    for name in ("One", "Two"):
        box.rules(f'plugin_overrides = {{ "connection:probe" = "probe_{name.lower()}:{name}" }}')
        checked = box.check()
        assert checked.code == 0 and checked.json["overrides"] == [{"id": "connection:probe", "entrypoint": f"probe_{name.lower()}:{name}"}]
        assert box.sandbox.cli("run", str(box.sandbox.workflow), "--json").json["output"] == name
        assert box.imported() == {name}
    text = box.sandbox.cli("check", str(box.sandbox.workflow)).out
    assert "Plugin overrides of the operator\n  connection:probe  probe_two:Two" in text
    box.rules('denied_plugins = ["connection:probe"]\nplugin_overrides = { "connection:probe" = "probe_two:Two" }')  # an override permits nothing
    assert "is disabled" in box.sandbox.cli("run", str(box.sandbox.workflow)).err


@pytest.mark.parametrize("entry", ["os:system", "probe_one:Other"])
def test_an_override_cannot_import_a_different_module(box: Box, entry: str) -> None:
    """Also if only one plugin provides the ID."""
    box.write()
    box.rules(f'plugin_overrides = {{ "connection:probe" = "{entry}" }}')
    done = box.sandbox.cli("run", str(box.sandbox.workflow))
    assert done.code == 1 and f"plugin_overrides names {entry} for connection:probe, but no installed plugin provides that" in done.err and box.imported() == set()


def test_only_the_operator_can_override(box: Box) -> None:
    line = 'plugin_overrides = { "connection:probe" = "probe_one:One" }'
    parent = box.sandbox.work / "workspace.toml"
    for name in ("workspace.toml", "config.toml", "[tool.unop]"):
        parent.write_text(line if name == "workspace.toml" else "")
        box.write(line if name == "config.toml" else "", line if name == "[tool.unop]" else "")
        for command in ("check", "run"):
            done = box.sandbox.cli(command, str(box.sandbox.workflow))
            assert done.code == 1 and f"{name}: only the operator policy can have 'plugin_overrides'" in done.err
    assert box.imported() == set()


@pytest.mark.parametrize("line", ['"probe" = "a:B"', '"connection:*" = "a:B"', '"connection:probe" = "a"', '"connection:probe" = "a b:C"'])
def test_a_wrong_override_is_an_error(box: Box, line: str) -> None:
    box.write()
    box.rules(f"plugin_overrides = {{ {line} }}")
    done = box.sandbox.cli("run", str(box.sandbox.workflow))
    assert done.code == 1 and "operator policy: plugin_overrides" in done.err


def test_two_local_plugins_with_one_name_are_two_plugins(box: Box) -> None:
    """The same text plugin:Class in two directories: an override cannot tell them apart."""
    box.plugin("copy", "connection:probe", "probe_one", "One")
    box.write()
    done = box.sandbox.cli("run", str(box.sandbox.workflow))
    assert done.code == 1 and "change the name of its module" in done.err and box.imported() == set()
