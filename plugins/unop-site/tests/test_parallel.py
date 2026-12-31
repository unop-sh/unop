"""The diagram of a route with parallel branches."""

from pathlib import Path

from unop_site.cli import build
from unop_site.reader import read

WORKFLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "fan"
# ///
from unop import Workflow
wf = Workflow()
''' + "".join(f'\n@wf.step("{name}")\nasync def {name}(ctx): return 1\n' for name in ("sort", "log", "tell", "close"))


def test_parallel_edges(tmp_path: Path) -> None:
    root = (tmp_path / "work").resolve()
    root.mkdir()
    (root / "workflow.py").write_text(WORKFLOW)
    (root / "routes.toml").write_text('[[routes]]\nfrom = "sort"\nfield = "n"\ngt = 3\nto = ["log", "tell"]\njoin = "any"\njoin_to = "close"\n')
    [page] = read(root)[0]
    label = {node.key: node.label for node in page.flow.nodes}
    assert {(label[a], label[b], words) for a, b, words in page.flow.edges} == {
        ("start", "sort", ""), ("sort", "log", "n > 3, in parallel"), ("sort", "tell", "n > 3, in parallel"), ("log", "close", "join any"), ("tell", "close", "join any"),
        ("sort", "log", "else"), ("log", "tell", ""), ("tell", "close", ""), ("close", "end", "")}
    build(root, tmp_path / "site")
    text = (tmp_path / "site" / f"{page.slug}.md").read_text()
    assert "to=log+tell join=any join_to=close" in text and "in parallel" in text
