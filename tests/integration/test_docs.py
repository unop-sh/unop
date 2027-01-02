"""The documents agree with the product: the plugin matrix, the links, the TOML blocks, the Python blocks, and the commands."""

import argparse
import ast
import importlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from unop.cli import build_parser
from unop.docs import topics
from unop.runtime import VERSION
from unop.schema import ConfigFile, Policy
from unop_daemon.config import Config as Daemon
from unop_hub.nodes import Config as Hub

ROOT = Path(__file__).parents[2]
GUIDES = [ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "core/README.md", ROOT / "plugins/README.md", ROOT / "bundle/README.md", *sorted((ROOT / "docs").glob("*.md"))]
PAGES = [*GUIDES, *sorted(ROOT.glob("plugins/*/README.md")), *sorted(ROOT.glob("examples/*/README.md"))]
GROUPS = ["Models", "Protocols", "Auth & Secrets", "Approvals", "Governance & Isolation", "Storage & Scale", "Surfaces & UI"]
PROJECTS = {path.parent.name: tomllib.loads(path.read_text(encoding="utf-8"))["project"] for path in sorted(ROOT.glob("plugins/*/pyproject.toml"))}
BUNDLE = tomllib.loads((ROOT / "bundle/pyproject.toml").read_text(encoding="utf-8"))
PROGRAMS = {name for project in PROJECTS.values() for name in project.get("scripts", {})}

each_page = pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))
each_guide = pytest.mark.parametrize("page", GUIDES, ids=lambda page: str(page.relative_to(ROOT)))


def prose(page: Path) -> str:
    return re.sub(r"^ *```.*?^ *```$", "", page.read_text(encoding="utf-8"), flags=re.M | re.S)


def blocks(page: Path, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```$", page.read_text(encoding="utf-8"), re.M | re.S)


def anchors(page: Path) -> set[str]:
    """The addresses that GitHub gives to the headings."""
    return {re.sub(r"[^\w -]", "", title.lower()).strip().replace(" ", "-") for title in re.findall(r"^#+ (.+)$", prose(page), re.M)}


def test_each_package_is_ready_for_a_release() -> None:
    """All packages have the version of core, and each one needs at least this version of the others."""
    core = tomllib.loads((ROOT / "core/pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert core["version"] == VERSION
    for project in [core, BUNDLE["project"], *PROJECTS.values()]:
        assert project["version"] == VERSION and project["license"] == "Apache-2.0" and project["urls"]["Repository"], project["name"]
        needs = [*project["dependencies"], *(need for extra in project.get("optional-dependencies", {}).values() for need in extra)]
        assert all(need.endswith(f">={VERSION}") for need in needs if need.startswith("unop")), project["name"]


def libraries(name: str, extras: set[str] | None = None) -> set[str]:
    """What a plugin needs from other projects, also through other plugins. extras: of this plugin. None: all."""
    project, found = PROJECTS[name], set()
    optional = project.get("optional-dependencies", {})
    for need in [*project["dependencies"], *(need for extra in (optional if extras is None else extras) for need in optional[extra])]:
        other = re.match(r"(unop[a-z0-9-]*)(?:\[(.+?)\])?", need)
        if not other:
            found.add(need)
        elif other[1] != "unop":
            found |= libraries(other[1], set(filter(None, (other[2] or "").split(","))))
    return found


def test_the_bundle_has_each_plugin() -> None:
    """unop-plugins on PyPI: the code, the plugin IDs, the programs, and one extra for each folder in plugins/."""
    project, folders = BUNDLE["project"], {name: name.replace("-", "_") for name in PROJECTS}
    extras = {name: set(needs) for name, needs in project["optional-dependencies"].items()}
    models = re.search(r"^## Models\n(.*?)^## ", (ROOT / "plugins/README.md").read_text(encoding="utf-8"), re.M | re.S)
    assert models
    runners = [name for name in re.findall(r"^\| \[`(.+?)`\]", models[1], re.M) if any(id.startswith("runner:") for id in PROJECTS[name].get("entry-points", {}).get("unop.plugins", {}))]
    assert extras.pop("all") == set().union(*map(libraries, PROJECTS)) and extras.pop("ai") == set().union(*map(libraries, runners))
    assert extras == {name.removeprefix("unop-"): libraries(name) for name in PROJECTS}
    assert project["dependencies"] == [f"unop>={VERSION}"]
    assert project["scripts"] == {name: value for plugin in PROJECTS.values() for name, value in plugin.get("scripts", {}).items()}
    points = [item for plugin in PROJECTS.values() for item in plugin.get("entry-points", {}).get("unop.plugins", {}).items()]
    assert sorted(project["entry-points"]["unop.plugins"].items()) == sorted(points)
    code = {f"../plugins/{name}/{module}": module for name, module in folders.items()}
    assert BUNDLE["tool"]["hatch"]["build"]["targets"]["sdist"]["force-include"] == {"../LICENSE": "LICENSE"} | code
    assert all((ROOT / "bundle" / path / "py.typed").is_file() for path in code)
    assert sorted(re.findall(r"^\| \[`(.+?)`\]", (ROOT / "bundle/README.md").read_text(encoding="utf-8"), re.M)) == sorted(extras)


def test_each_install_line_is_possible() -> None:
    """PyPI has unop and unop-plugins only, and each extra of a page exists."""
    lines = []
    for page in PAGES:
        for line in re.findall(r"(?:pip install|uv add) ([^`#|&\n]*)", page.read_text(encoding="utf-8")):
            lines.append(line)
            for name, extras in re.findall(r"(unop[a-z0-9-]*)(?:\[(.+?)\])?", line):
                assert name in ("unop", "unop-plugins") and set(filter(None, extras.split(","))) <= set(BUNDLE["project"]["optional-dependencies"]), f"{page}: {line}"
    for wanted in ("unop", '"unop-plugins[studio]"', '"unop-plugins[import]"', '"unop-plugins[all]"'):
        assert sum(line.strip() == wanted for line in lines) >= 2, wanted


def test_the_matrix_has_each_plugin_one_time() -> None:
    text = (ROOT / "plugins/README.md").read_text(encoding="utf-8")
    assert re.findall(r"^## (.+)$", text, re.M) == GROUPS
    rows = re.findall(r"^\| \[`(unop-[a-z0-9-]+)`\]\((.+?)\) \| (.+?) \| .+ \| .+ \|$", text, re.M)
    assert sorted(name for name, _, _ in rows) == sorted(PROJECTS)
    for name, link, provides in rows:
        project = PROJECTS[name]
        real = {*project.get("entry-points", {}).get("unop.plugins", {}), *project.get("scripts", {})}
        assert link == name and set(re.findall(r"`(.+?)`", provides)) == real, name


@each_page
def test_links(page: Path) -> None:
    if page.parent.parent.name == "plugins" or page.parent.name in ("core", "bundle"):  # a wheel has only this page
        assert not re.findall(r"\]\((?!https?://|#)[^)]*\)", page.read_text(encoding="utf-8"))
    for link in re.findall(r"\]\(([^)\s]+)\)", prose(page)):
        if not re.match(r"[a-z]+:", link):
            path, _, anchor = link.partition("#")
            target = (page.parent / path).resolve() if path else page
            assert target.exists() and target.is_relative_to(ROOT), link
            assert not anchor or anchor in anchors(target), link


def fits(model: type[BaseModel], table: Any) -> bool:
    try:
        model.model_validate(table)
        return True
    except ValidationError:
        return False


@each_guide
def test_toml_blocks(page: Path) -> None:
    for text in blocks(page, "toml"):
        table = tomllib.loads(text)
        if "plugin" in table or "# vector.toml" in text:  # plugin.toml, and a file of a different product
            continue
        files: list[type[BaseModel]] = [Policy] if "policy.toml" in text else [ConfigFile, Policy, Daemon, Hub]
        assert any(fits(model, table.get("tool", {}).get("unop", table)) for model in files), text


@each_guide
def test_python_blocks(page: Path) -> None:
    for text in blocks(page, "python"):
        compile(text, str(page), "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def commands(page: Path) -> Iterator[str]:
    yield from re.findall(r"`(?:uv run )?(unop(?: [^`]*)?)`", prose(page).replace("\\|", "|"))
    for text in blocks(page, "bash"):
        yield from re.findall(r"(?:^|&& |\| )(?:uv run )?(unop [^&|#\n]*)", text.replace("\\\n", " "), re.M)
    for text in blocks(page, "text"):  # a prompt for an assistant
        yield from re.findall(r"uv run (unop [^&,\n]*)", text)


def test_commands() -> None:
    def tables(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
        return {name: inner for action in parser._actions if isinstance(action, argparse._SubParsersAction) for name, inner in action.choices.items()}

    known, count = tables(build_parser()), 0
    for page in PAGES:
        for command in commands(page):
            words = command.split()[1:]
            if not words or not re.fullmatch(r"[a-z][a-z-]*", words[0]):
                continue  # the program alone, or a placeholder such as NAME
            count += 1
            if f"unop-{words[0]}" in PROGRAMS:
                continue
            assert words[0] in known, f"{page}: {command}"
            parser = known[words[0]]
            if (inner := tables(parser)) and len(words) > 1 and not words[1].startswith("-"):
                assert set(words[1].split("|")) <= set(inner), f"{page}: {command}"
                parser = inner.get(words[1], parser)
            options = {option for action in parser._actions for option in action.option_strings}
            for word in words[1:]:
                if re.match(r"--?[a-z]", word):
                    assert word.partition("=")[0] in options, f"{page}: {command}"
    assert count > 100


@pytest.mark.parametrize(("module", "port"), [("unop_daemon", 7070), ("unop_hub", 7080), ("unop_graphql", 7090), ("unop_a2a", 7110)])
def test_the_help_of_a_server_has_its_default_port(module: str, port: int, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        importlib.import_module(f"{module}.server").main(["--help"])
    assert f"default: {port}" in capsys.readouterr().out


ACCEPT = "import sys; from pathlib import Path; from unop import manifest, policy; m = manifest.load(Path(sys.argv[1])); policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))"


@pytest.mark.parametrize("name", PROJECTS)
def test_the_quick_start_of_each_plugin_works(name: str, tmp_path: Path) -> None:
    """The first block of the page that 'unop docs' shows, in an empty directory. A person answers y to the last command."""
    assert name.removeprefix("unop-") in topics()
    page = (ROOT / "plugins" / name / "README.md").read_text(encoding="utf-8")
    found = re.search(r"^## Quick start\n.*?^```bash\n(.*?)^```$", page, re.M | re.S)
    assert found, "no quick start"
    before, last = found[1].rstrip("\n").rsplit("\n", 1)
    written = "unop-import orders.json --out ." in before if name == "unop-import" else "cat > config.toml" in before and "cat > workflow.py" in before  # unop-import writes both files itself
    assert written and "unop check workflow.py" in before and "--dry-run" in last
    env = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path)}  # HOME=$PWD of the block has the same value
    script = f'set -e\n{before}\n"{sys.executable}" -c "{ACCEPT}" workflow.py\n{last}\n'
    done = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    assert done.returncode == 0 and "Problems" not in done.stdout and "no call used the fixture" not in done.stderr, done.stdout + done.stderr
    assert "state      SUCCEEDED" in done.stdout + done.stderr


def test_the_guide_for_knowledge_works(tmp_path: Path) -> None:
    before, last = blocks(ROOT / "docs/rag-and-knowledge.md", "bash")[0].rstrip("\n").rsplit("\n", 1)
    script = f'set -e\n{before}\n"{sys.executable}" -c "{ACCEPT}" workflow.py\n{last}\n'
    done = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=home(tmp_path), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    out = done.stdout + done.stderr
    assert done.returncode == 0 and "state      SUCCEEDED" in out and "Problems" not in out and "no call used the fixture" not in out, out


def home(path: Path) -> dict[str, str]:
    return {"PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}", "HOME": str(path)}


def test_the_programs_of_the_blocks_exist() -> None:
    for page in PAGES:
        for language in ("bash", "text"):
            for text in blocks(page, language):
                for program in re.findall(r"^(?:.*&& )?(?:uv run )?(unop-[a-z0-9-]+)(?= |$)", text, re.M):
                    assert program in PROGRAMS, f"{page}: {program}"


def test_one_sentence_is_a_complete_request() -> None:
    """No page has a long prompt. The files that the assistant reads have the rules, and they leave the decision to the person."""
    readme, guide = (blocks(ROOT / page, "text")[0] for page in ("README.md", "docs/getting-started.md"))
    assert guide == "Build a unop workflow for this article: ADDRESS OF THE PAGE\n"
    for part in ("Clone https://github.com/unop-sh/unop,", "uv sync --all-packages", "uv run unop skills install --global", "build a unop workflow for <"):
        assert part in " ".join(readme.split()) and readme.count("\n") == 3, part
    for page in PAGES:
        for text in blocks(page, "text"):
            assert "Do not accept" not in text and "Repeat until" not in text, f"{page}: a rule for the assistant is in a prompt"
    agents, skill = ((ROOT / path).read_text(encoding="utf-8") for path in ("AGENTS.md", "core/unop/skills/unop-from-docs/SKILL.md"))
    assert "unop skills unop-from-docs" in agents and "one plain sentence" in agents and "Stop at the acceptance" in agents
    for rule in ("Do not do this yourself", "Picture", "PDF", ".docx", "Folder", "TODO", "fixtures.json", "config.toml", "@wf.undo", "names of the secrets", "--accept"):
        assert rule in skill, rule


@pytest.mark.parametrize("page", sorted(ROOT.glob("examples/*/README.md")), ids=lambda page: page.parent.name)
def test_an_example_opens_with_its_value_a_dry_run_and_a_prompt(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    assert re.match(r"# .+\n\n\*\*[^*\n]+\.\*\*\n\n## Try it in 15 seconds\n", text)
    assert re.findall(r"^## (.+)$", text, re.M)[1] == "Ask your AI to customize this"
    assert "--dry-run" in blocks(page, "bash")[0]
    prompt = blocks(page, "text")[0]
    assert f"examples/{page.parent.name} " in prompt and prompt.count("\n") == 1
    assert "**For the assistant:** follow `AGENTS.md`. Keep " in text


@pytest.mark.parametrize("name", ["README.md", "docs/getting-started.md"])
def test_the_hands_on_door_works(name: str, tmp_path: Path) -> None:
    """The commands in the order of the page. A person answers y to --accept."""
    lines = [line for text in blocks(ROOT / name, "bash") for line in text.splitlines() if " payment" in line]
    assert [line.split()[1] for line in lines] == ["init", "check", "run"]
    lines[1] = f'{lines[1].removesuffix(" --accept")}\n"{sys.executable}" -c "{ACCEPT}" payment/workflow.py'
    start = time.monotonic()
    done = subprocess.run(["bash", "-c", "set -e\n" + "\n".join(lines)], cwd=tmp_path, env=home(tmp_path), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    assert done.returncode == 0 and "state      SUCCEEDED" in done.stdout + done.stderr, done.stdout + done.stderr
    assert "WOULD_ASK" in done.stdout + done.stderr and time.monotonic() - start < 90


def test_the_guide_has_each_template() -> None:
    rows = re.findall(r"^\| `([a-z-]+)` \|", (ROOT / "docs/getting-started.md").read_text(encoding="utf-8"), re.M)
    assert sorted(rows) == sorted(path.parent.name for path in ROOT.glob("core/unop/templates/*/workflow.py"))


def test_the_buttons_of_the_guides_exist() -> None:
    script = "".join(path.read_text(encoding="utf-8") for path in ROOT.glob("plugins/unop-*/unop_*/ui/*.js"))
    for label in ("Run", "Approve", "Deny", "Dry run", "Rollback", "Undo the changes", "New workflow"):
        assert f'"{label}"' in script, label
        assert f"**{label}**" in (ROOT / "docs/getting-started.md").read_text(encoding="utf-8"), label


def test_the_buttons_of_the_first_example_work(tmp_path: Path) -> None:
    """Run, Approve, and Rollback of 'Try the buttons first', with the requests that the page sends."""
    (tmp_path / "hello.py").write_bytes((ROOT / "examples/01_hello_mock.py").read_bytes())
    env = home(tmp_path)
    subprocess.run([sys.executable, "-c", ACCEPT, "hello.py"], cwd=tmp_path, env=env, check=True, timeout=30)
    with subprocess.Popen(["unop-studio", "--root", ".", "--port", "0"], cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as server:
        try:
            assert server.stdout
            url = server.stdout.readline().split(": ", 1)[1].strip().removesuffix("/login")
            token = (tmp_path / ".config/unop/daemon.token").read_text(encoding="utf-8").strip()

            def send(path: str, body: dict[str, Any] | None = None) -> Any:
                data = None if body is None else json.dumps(body).encode()
                with urllib.request.urlopen(urllib.request.Request(f"{url}/api/{path}", data, {"Authorization": f"Bearer {token}"}), timeout=30) as reply:
                    return json.load(reply)

            def wait(run_id: str, state: str) -> None:
                end = time.monotonic() + 30
                while (now := send(f"runs/{run_id}")["state"]) != state:
                    assert time.monotonic() < end, now
                    time.sleep(0.1)

            run_id = send("runs", {"path": "hello.py", "vars": {}})["run_id"]
            wait(run_id, "WAITING_APPROVAL")
            approval = send("approvals")[0]
            assert approval["undo"] == "undo_create_note"
            send(f"approvals/{approval['approval_id']}", {"grant": True})
            wait(run_id, "SUCCEEDED")
            send(f"runs/{run_id}/rollback", {})
            wait(run_id, "ROLLED_BACK")
        finally:
            server.terminate()


def test_a_page_of_a_wheel_names_the_repository() -> None:
    """A wheel has no docs/ and no examples/. A page that names one of their files says where it is."""
    for page in [ROOT / "core/README.md", *ROOT.glob("plugins/*/README.md")]:
        for part in re.split(r"\n\s*\n|\n(?=[-|] )", prose(page)):
            if re.search(r"`(?:docs|examples|arch|sandbox)/", part):
                assert "source repository" in part, f"{page}: {part}"
