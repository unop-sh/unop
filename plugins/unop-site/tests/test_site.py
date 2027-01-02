"""Offline tests. Each workflow in the test workspace would leave a mark if its code were executed."""

import json
import os
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from unop_site.cli import LIST, SiteError, build, main
from unop_site.reader import read
from unop_ui.assets import AssetError

VALUE = "p&ss_<word>-0123456789"
HEAD = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "{name}"
{extra}# ///
"""{text}"""
from pathlib import Path
Path({mark!r}).touch()
from unop import Workflow
wf = Workflow()
'''
API = '''# [tool.unop.connections.api]
# base_url = "https://api.example.com"
# methods = ["GET", "POST", "DELETE"]
# paths = ["/v1/*"]
# secret_ref = "env://SITE_TOKEN"
'''


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SITE_TOKEN", VALUE)
    root = tmp_path / "work"

    def write(path: str, name: str, body: str, extra: str = "", text: str = "A test.") -> None:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(HEAD.format(name=name, extra=extra, text=text, mark=str(tmp_path / "EXECUTED")) + body)

    write("deploy/workflow.py", "deploy", '''
@wf.undo("remove")
async def take_back(ctx, data): await ctx.request("api", "DELETE", "/v1/x", irreversible=True)

@wf.step("assess")
async def assess(ctx): return {"risk": "low"}

@wf.step("board")
async def board(ctx): return None

@wf.step("ship")
async def ship(ctx): await ctx.request("api", "POST", "/v1/deploys", undo="remove", json={})
''', API, "Deploy it. <script>alert(1)</script> | `x`")
    (root / "deploy/routes.toml").write_text('[[routes]]\nfrom = "assess"\nfield = "risk"\nequals = "low"\nto = "ship"\n[[routes]]\nfrom = "board"\nto = "end"\n')
    (root / "deploy/hooks.toml").write_text('[[hooks]]\non = "call.before"\nmatch = "POST *"\ncommand = ["python3", "guard.py"]\n')
    write("audit/workflow.py", "audit", f'''
@wf.step("look")
async def look(ctx): return 1

@wf.step("tell")
async def tell(ctx, number): return "{VALUE}"

@wf.main
async def main(ctx):
    await tell(ctx, await look(ctx))
    return await ctx.subflow("ticket")
''', f'# [tool.unop.subflows]\n# ticket = "subflows/ticket/workflow.py"\n# [tool.unop.vars]\n# team = "private-team"\n', f"Uses {VALUE} here.")
    write("audit/subflows/ticket/workflow.py", "ticket", '@wf.step("create")\nasync def create(ctx): await ctx.request("api", "POST", "/v1/t", irreversible=True)\n', API)
    (root / "workspace.toml").write_text('agent_dirs = [".agents"]\n')
    (root / ".agents/skills/triage").mkdir(parents=True)
    (root / ".agents/skills/triage/SKILL.md").write_text("---\nname: triage\ndescription: d\n---\nx\n")
    (root / "helper.py").write_text("raise SystemExit('not a workflow')\n")
    (root / ".venv").mkdir()
    (root / ".venv/hidden.py").write_text((root / "deploy/workflow.py").read_text())
    return root


def page(out: Path, name: str) -> str:
    return (out / name).read_text()


def test_the_pages_have_the_exact_authority(box: Path, tmp_path: Path) -> None:
    out = tmp_path / "site"
    assert build(box, out) == (3, [])
    text = page(out, "deploy.md")
    for row in ("| `api` | `https://api.example.com` | `GET POST DELETE` | `/v1/*` | `env://SITE_TOKEN` |",
                "| `take_back` | `DELETE https://api.example.com/v1/x` | `no question` | `is an undo action` |",
                "| `ship` | `POST https://api.example.com/v1/deploys` | `ask first` | `remove` |",
                "| `call.before` | `POST *` | `python3 guard.py` | `hooks.toml` |", "| `skills` | `triage` |"):
        assert row in text, row
    for command in ("check", "run"):
        assert f"\nunop {command} deploy/workflow.py\n" in text
    assert "unop replay RUN_ID" in text and "unop rollback RUN_ID" in text and "unop logs RUN_ID --jsonl" in text
    assert "`1 of 1`" in page(out, "index.md") and "`0 of 1`" in page(out, "index.md")  # undo coverage, also of a subflow
    child = page(out, "audit.md")
    assert "## Subflow ticket: Requests" in child and "cannot be undone" in child and "audit-subflows-ticket.md" in child
    assert "`team`" in child and "private-team" not in child  # the name of a variable, not its value


def test_composed_gates_and_a_database_in_plain_words(box: Path, tmp_path: Path) -> None:
    pytest.importorskip("unop_gates")
    config = tmp_path / "home/.config/unop"
    config.mkdir(parents=True)
    table = '[connections.tickets]\ntype = "postgres"\nbase_url = "postgres://app@db.example.com:5432"\nmethods = ["QUERY", "EXECUTE"]\npaths = ["ops/*"]\n'
    (config / "policy.toml").write_text('approval = "compose"\n[plugins.compose]\nquorum = { required = 2, drivers = ["terminal", "terminal"] }\n' + table)
    (box / "close.py").write_text(HEAD.format(name="close", extra="# [tool.unop.connections.tickets]\n" + "".join(f"# {line}\n" for line in table.splitlines()[1:]), text="Close.", mark="x") + '''
@wf.step("close")
async def close(ctx):
    await ctx.request("tickets", "QUERY", "ops/state", params=[7])
    await ctx.request("tickets", "EXECUTE", "ops/close", params=[7], irreversible=True)
''')
    out = tmp_path / "site"
    build(box, out)
    text = page(out, "close.md")
    for line in ("- the database on db.example.com:5432 (connection tickets)", "- Read data from the database ops on db.example.com:5432 (QUERY postgres://app@db.example.com:5432/ops/state)",
                 "- Change data in the database ops on db.example.com:5432", "asks a person first, cannot be undone",
                 "- 2 approvals from different persons or systems are necessary, from these 2: terminal; terminal"):
        assert line in text, line + text
    assert "<dt>Who approves</dt><dd>2 approvals from different persons" in page(out, "close.html")


def test_the_diagrams_follow_routes_main_and_subflows(box: Path) -> None:
    pages = {item.name: item for item in read(box)[0]}

    def edges(name: str) -> list[tuple[str, str, str]]:
        flow = pages[name].flow
        label = {node.key: node.label for node in flow.nodes}
        return [(label[a], label[b], words) for a, b, words in flow.edges]

    assert pages["deploy"].flow.exact and edges("deploy") == [
        ("start", "assess", ""), ("assess", "ship", "risk = low"), ("assess", "board", "else"), ("board", "end", ""), ("ship", "end", "")]
    assert not pages["audit"].flow.exact and edges("audit") == [
        ("start", "look", ""), ("look", "tell", ""), ("tell", "ticket", ""), ("ticket", "end", "")]
    assert [node.gate for node in pages["deploy"].flow.nodes if node.label == "ship"] == ["ask"]


def test_no_workflow_code_is_executed(box: Path, tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, "-m", "unop_site", "build", str(box), "--out", str(tmp_path / "site")], env=dict(os.environ)
                          | {"PYTHONPATH": ":".join(path for path in sys.path if path)}, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "3 workflows" in done.stdout, done.stderr
    assert not (tmp_path / "EXECUTED").exists() and not (box / ".runtime").exists()
    subprocess.run([sys.executable, str(box / "helper.py")], timeout=30)
    subprocess.run([sys.executable, str(box / "deploy/workflow.py"), "--help"], capture_output=True, timeout=30,
                   env=dict(os.environ) | {"PYTHONPATH": ":".join(path for path in sys.path if path)})
    assert (tmp_path / "EXECUTED").exists()  # the mark works


def test_theme_directory(box: Path, tmp_path: Path) -> None:
    look = tmp_path / "look"
    look.mkdir()
    (look / "theme.css").write_text(":root { --accent: teal; }")
    build(box, tmp_path / "site", look)
    text = page(tmp_path / "site", "index.html")
    assert "--accent: teal" in text and text.index("--surface-raised:") < text.index("--accent: teal") and "default-src 'none'" in text
    (look / "theme.css").write_text("</style><script>alert(1)</script>")
    with pytest.raises(AssetError):
        build(box, tmp_path / "site", look)
    (look / "theme.css").unlink()
    (look / "theme.css").symlink_to(box / "deploy/workflow.py")
    assert main(["build", str(box), "--out", str(tmp_path / "site"), "--theme", str(look)]) != 0


def test_no_secret_value_and_no_markup_from_a_workflow(box: Path, tmp_path: Path) -> None:
    from html import escape
    out = tmp_path / "site"
    build(box, out)
    whole = "".join(file.read_text() for file in out.iterdir())
    for form in (VALUE, escape(VALUE), VALUE.replace("_", "\\_"), "0123456789", str(tmp_path)):
        assert form not in whole, form
    assert "[REDACTED]" in page(out, "audit.html") and "<script>alert" not in whole


class Checker(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.open: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.links += [value or "" for name, value in attrs if name in ("href", "src")]
        if tag not in ("meta", "link", "input", "br"):
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None: ...

    def handle_endtag(self, tag: str) -> None:
        assert self.open.pop() == tag


def test_the_site_is_complete_without_a_network(box: Path, tmp_path: Path) -> None:
    out = tmp_path / "site"
    build(box, out)
    for file in out.glob("*.html"):
        checker = Checker()
        checker.feed(file.read_text())
        assert not checker.open and checker.links and all((out / link).is_file() for link in checker.links), file
    for file in out.glob("*.md"):
        assert all((out / link).is_file() for link in re.findall(r"\]\(([^)]+)\)", file.read_text()))
    rows = re.findall(r'data-text="([^"]*)"', page(out, "index.html"))
    assert len(rows) == 3 and any("https://api.example.com" in row and "assess" in row for row in rows)


def test_two_builds_are_equal_and_old_pages_go(box: Path, tmp_path: Path) -> None:
    out = tmp_path / "site"
    build(box, out)
    before = {file.name: file.read_text() for file in out.iterdir()}
    build(box, out)
    assert before == {file.name: file.read_text() for file in out.iterdir()}
    (out / "mine.txt").write_text("keep")
    (box / "deploy/workflow.py").unlink()
    build(box, out)
    assert not (out / "deploy.html").exists() and (out / "mine.txt").read_text() == "keep"


def test_other_directories_are_safe(box: Path, tmp_path: Path) -> None:
    out = tmp_path / "site"
    out.mkdir()
    (out / "index.html").write_text("my page")
    with pytest.raises(SiteError, match="other files"):
        build(box, out)
    assert page(out, "index.html") == "my page"
    victim = tmp_path / "victim.html"
    victim.write_text("x")
    (out / LIST).write_text(json.dumps(["../victim.html", "index.html", 7][:2]))
    build(box, out)
    assert victim.exists()


def test_a_broken_workflow_is_on_the_index(box: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (box / "broken.py").write_text("# /// script\n# [tool.unop]\n# nme = 1\n# ///\n")
    (box / "syntax.py").write_text('# /// script\n# [tool.unop]\n# name = "syntax"\n# ///\ndef (\n')
    out = tmp_path / "site"
    assert main(["build", str(box), "--out", str(out)]) == 1
    error = capsys.readouterr().err
    assert "broken.py: [tool.unop]: 'nme' is not a key. Did you mean 'name'?" in error and "syntax.py" in error
    assert "cannot be read" in page(out, "index.md") and "nme" in page(out, "broken.html") and (out / "deploy.html").exists()
    assert main(["build", str(tmp_path / "home"), "--out", str(out)]) == 1 and "not a directory" in capsys.readouterr().err


def test_names_that_make_the_same_file_name(box: Path, tmp_path: Path) -> None:
    for name in ("a/b.py", "a-b.py", "index.py"):
        (box / name).parent.mkdir(exist_ok=True)
        (box / name).write_text((box / "deploy/workflow.py").read_text())
    pages = read(box)[0]
    slugs = [item.slug.lower() for item in pages]
    assert len(set(slugs)) == len(pages) == 6 and "index" not in slugs
