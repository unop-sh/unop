"""The program unop-site."""

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from unop.defaults.secrets import Redactor
from unop.manifest import ManifestError
from unop_ui.assets import AssetError, Assets

from . import render
from .reader import read

UI = Path(__file__).parent / "ui"
LIST = ".unop-site.json"  # the files of the last build. Only these can be deleted


class SiteError(Exception):
    pass


def build(workspace: Path, out: Path, theme: Path | None = None) -> tuple[int, list[str]]:
    """Write the site. Return the number of workflows, and an error line for each one that cannot be read."""
    if not workspace.is_dir():
        raise SiteError(f"{workspace} is not a directory")
    pages, names = read(workspace)
    if not pages:
        raise SiteError(f"no workflow in {workspace}")
    redactor = Redactor(value for name in names if (value := os.environ.get(name)))
    for page in pages:  # before the pages are made: an escaped text has a different form
        page.name, page.summary, page.error = map(redactor.redact, (page.name, page.summary, page.error))
        page.plan, page.models, page.variables = map(redactor.clean, (page.plan, page.models, page.variables))
        for node in page.flow.nodes:
            node.label = redactor.redact(node.label)
        page.flow.edges = [(source, target, redactor.redact(words)) for source, target, words in page.flow.edges]
    title, slugs = workspace.resolve().name, {page.path: page.slug for page in pages}
    look = render.shell(Assets(UI, ui_dir=str(theme.absolute()) if theme else ""), title)
    files = {"index.html": render.index_html(look, title, pages), "index.md": render.index_markdown(title, pages)}
    for page in pages:
        files[f"{page.slug}.html"], files[f"{page.slug}.md"] = render.page_html(look, page, slugs), render.page_markdown(page, slugs)

    old: list[str] = []
    if out.exists() and any(out.iterdir()):
        try:
            old = [name for name in json.loads((out / LIST).read_text(encoding="utf-8")) if re.fullmatch(r"[A-Za-z0-9_-]+\.(html|md)", name, re.A)]
        except (OSError, TypeError, ValueError):
            raise SiteError(f"{out} has other files. Use a new directory, or a directory of unop-site") from None
    out.mkdir(parents=True, exist_ok=True)
    (out / LIST).write_text(json.dumps(sorted({*old, *files})), encoding="utf-8")  # before the pages: an interrupted build can be repeated
    for name, text in files.items():
        (out / name).write_text(redactor.redact(text), encoding="utf-8")
    for name in set(old) - files.keys():
        (out / name).unlink(missing_ok=True)
    (out / LIST).write_text(json.dumps(sorted(files)) + "\n", encoding="utf-8")
    return len(pages), [f"{page.path}: {page.error}" for page in pages if page.error]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-site", description="Static documentation pages for a unop workspace.")
    make = parser.add_subparsers(dest="command", required=True).add_parser(
        "build", help="Write HTML and Markdown pages. It does not execute workflow code.")
    make.add_argument("workspace", type=Path)
    make.add_argument("--out", type=Path, required=True, help="a new directory, or the directory of an earlier build")
    make.add_argument("--theme", type=Path, metavar="DIR", help="files that replace tokens.css, theme.css, style.css, index.html, or app.js")
    args = parser.parse_args(argv)
    try:
        count, errors = build(args.workspace, args.out, args.theme)
    except (AssetError, SiteError, ManifestError, OSError) as error:
        print(f"unop-site: {error}", file=sys.stderr)
        return 1
    for line in errors:
        print(f"unop-site: {line}", file=sys.stderr)
    print(f"{count} workflow{"" if count == 1 else "s"}: {args.out / 'index.html'}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
