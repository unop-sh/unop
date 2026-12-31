"""Each preset is a correct pack, and the program never replaces a file."""

import json
import re
import tomllib
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import unop_connectors as presets
from unop import plugins
from unop.contracts import Request
from unop.manifest import ManifestError, load
from unop.packs import expand
from unop.policy import OPERATOR_ONLY
from unop.schema import Connection
from unop_connectors.cli import main

WANTED = {"servicenow", "jira", "linear", "github", "gitlab", "pagerduty", "datadog", "cloudflare", "zendesk", "slack", "teams", "discord", "gmail", "google-drive",
          "google-sheets", "google-calendar", "ms-graph", "notion", "confluence", "airtable", "stripe", "hubspot", "salesforce", "shopify", "twilio", "resend", "sendgrid",
          "quickbooks", "xero", "okta"}
MODELS = {"deepseek", "qwen-dashscope", "moonshot-kimi", "zhipu-glm", "minimax", "ollama", "vllm", "openrouter", "groq", "together", "fireworks"}
VECTORS = {"qdrant", "pinecone", "weaviate", "chroma", "milvus"}
LOCAL = {"ollama", "vllm"}
WANTED |= MODELS | VECTORS
TEMPLATED = {"qdrant", "pinecone", "weaviate", "milvus", "servicenow", "jira", "confluence", "zendesk", "salesforce", "shopify", "okta"}
FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# ///
from unop import Workflow
wf = Workflow()
'''


def test_there_are_46_presets_and_each_has_an_entry_point() -> None:
    ids = {item.name for item in entry_points(group="unop.plugins") if item.value.startswith("unop_connectors:")}
    assert set(presets.names()) == WANTED and len(WANTED) == 46
    assert ids == {f"pack:{name}" for name in WANTED}


@pytest.mark.parametrize("name", sorted(MODELS))
def test_a_model_preset_works_for_the_runner_and_for_the_endpoints(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    [(key, row)] = plugins.load(f"pack:{name}")()["connections"].items()
    connection = Connection.model_validate(row)
    assert (key, connection.type, connection.methods) == (name, "model-api", ["POST"]) and (connection.secret_ref is None) == (name in LOCAL)
    driver = plugins.load("connection:model-api")()
    args: Any = {"model": "m", "messages": [], "input": "a", "query": "a", "documents": ["a"], "prompt": "a", "voice": "a", "file": {"base64": "", "name": "a"}}
    for path in connection.paths:
        driver.canonicalize(Request(name, "POST", f"{connection.base_url}/{path}", args))
    if connection.secret_ref:
        monkeypatch.setenv(connection.secret_ref.removeprefix("env://"), "test-key")
    settings: Any = plugins.load("runner:openai-compat")(preset=name).spec("m").settings
    url = settings["base_url"]
    assert f"{url}/chat/completions" in {f"{connection.base_url}/{path}" for path in connection.paths}
    assert "# Documentation: https://" in presets.text(name) and "# Secret: " in presets.text(name)


@pytest.mark.parametrize("name", sorted(WANTED - MODELS))
def test_a_preset_is_a_correct_connection(name: str) -> None:
    data = plugins.load(f"pack:{name}")()
    assert set(data) == {"description", "connections"} and set(data["connections"]) == {name}
    row = data["connections"][name]
    connection = Connection.model_validate(row)
    assert connection.expect_content_type == "application/json" and connection.base_url.startswith("https://")
    assert re.match(r"(env|oauth|vault)://[\w/#-]+$", connection.secret_ref or "") and not any(OPERATOR_ONLY.fullmatch(key) for key in row)
    assert ("{" in connection.base_url) == (name in TEMPLATED)
    assert all(path.startswith("/") and path != "/*" for path in connection.paths)
    assert "# Documentation: https://" in presets.text(name) and "# Secret: " in presets.text(name)


def test_all_presets_work_in_one_manifest(tmp_path: Path) -> None:
    refs = [f"pack:{name}" for name in sorted(WANTED)]
    layers, used, _ = expand([("config.toml", tmp_path, {"packs": refs})], tmp_path)
    assert set(layers[0]["connections"]) == WANTED and len(used) == 46 and not any(pack.ignored for pack in used)


def test_an_unknown_name_is_not_a_preset() -> None:
    with pytest.raises(LookupError):
        presets.text("../cli")
    with pytest.raises(AttributeError):
        presets.nothing  # noqa: B018


def test_init_pack_makes_a_file_that_a_workflow_can_use(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pack = tmp_path / "packs/shared.toml"
    assert main(["init-pack", "notion", "google-drive", "notion", "--output", str(pack)]) == 0
    assert tomllib.loads(pack.read_text())["connections"] == presets.read("notion")["connections"] | presets.read("google-drive")["connections"]
    pack.write_text("# mine\n" + pack.read_text())
    assert main(["init-pack", "jira", "--output", str(pack)]) == 1 and "did not change" in capsys.readouterr().err
    assert pack.read_text().startswith("# mine")
    (tmp_path / "workspace.toml").write_text("")
    flow = tmp_path / "flows/one/workflow.py"
    flow.parent.mkdir(parents=True)
    flow.write_text(FLOW)
    (flow.parent / "config.toml").write_text('packs = ["../../packs/shared.toml"]\n[workflow]\nname = "one"\n[connections.old]\nuse = "notion"\nheaders = { Notion-Version = "2025-09-03" }\n')
    connections: Any = load(flow).data["connections"]
    assert connections["old"]["headers"] == {"Notion-Version": "2025-09-03"} != connections["notion"]["headers"]


def test_a_wrong_name_writes_no_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init-pack", "github", "nothing", "--output", str(tmp_path / "a/b.toml")]) == 1
    assert main(["show", "nothing"]) == 1 and "no preset nothing" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_list_and_show(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list"]) == 0 and len(capsys.readouterr().out.splitlines()) == 46
    assert main(["list", "--json"]) == 0 and set(json.loads(capsys.readouterr().out)) == WANTED
    assert main(["show", "github"]) == 0 and capsys.readouterr().out == presets.text("github")


def test_a_preset_does_not_replace_a_connection_of_the_author(tmp_path: Path) -> None:
    flow = tmp_path / "workflow.py"
    flow.write_text(FLOW)
    (tmp_path / "config.toml").write_text('packs = ["pack:github"]\n[workflow]\nname = "one"\n[connections.github]\nbase_url = "https://example.com"\nmethods = ["GET"]\npaths = ["/"]\n')
    with pytest.raises(ManifestError, match='Write use = "github"'):
        load(flow)
