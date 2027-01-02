"""Article I.2: core imports the standard library, pydantic, and unop only."""

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

CORE = Path(__file__).parents[1]
VENDORS = ["openai", "agents", "anthropic", "langchain", "langchain_core", "litellm", "boto3", "google.genai",
           "requests", "httpx", "kubernetes", "redis"]


def test_import_succeeds_when_vendor_sdks_are_blocked() -> None:
    code = (f"import sys\nfor name in {VENDORS!r}: sys.modules[name] = None\n"
            "import importlib, pkgutil, unop\n"
            "for m in pkgutil.walk_packages(unop.__path__, 'unop.'): importlib.import_module(m.name)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_source_imports_only_permitted_packages() -> None:
    permitted = sys.stdlib_module_names | {"pydantic", "unop"}
    for path in (CORE / "unop").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
            for name in names:
                assert name.split(".")[0] in permitted, f"{path}: {name}"


def test_pydantic_is_the_only_runtime_dependency() -> None:
    project = tomllib.loads((CORE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == ["pydantic>=2"]
    assert "optional-dependencies" not in project


FILES = [path for path in (CORE / "unop").rglob("*") if path.is_file() and "__pycache__" not in path.parts]
HOSTS = re.compile(r"(?:[\w-]+\.)*example\.(?:com|org|net)|127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]|host|\{[^}]*\}")
NAMES = re.compile(r"claude|codex|opencode|anthropic|openai|gemini|google|microsoft|azure|github|gitlab|slack|discord|atlassian|jira|notion\.|hubspot|salesforce|"
                   r"linear\.app|hashicorp|datadog|pagerduty|stripe", re.I)
FORMATS = re.compile(r"PreToolUse|PostToolUse|UserPromptSubmit|SessionStart|hookSpecificOutput|settings\.json|mcpServers|developer_instructions|CLAUDE_|\$ARGUMENTS")


def test_no_vendor_name_or_address_in_core() -> None:
    assert len(FILES) > 30
    for path in FILES:
        text = path.read_text(encoding="utf-8")
        hosts = {url for url in re.findall(r"https?://([^/\s\"'`<>)\\:,]+|\[::1\])", text) if not HOSTS.fullmatch(url)}
        assert not hosts, f"{path}: {hosts}"
        assert not (found := NAMES.search(text)), f"{path}: {found}"


def test_core_parses_no_format_of_an_agent_harness() -> None:
    assert not (CORE / "unop/agentdir.py").exists() and not list((CORE / "unop").rglob("oauth_presets*"))
    for path in FILES:
        if path.suffix == ".py":
            assert not (found := FORMATS.search(path.read_text(encoding="utf-8"))), f"{path}: {found}"
