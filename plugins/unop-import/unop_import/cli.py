"""unop-import: turn the exported workflows of other products into unop workflows, and unop workflows into other formats."""

import argparse
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from .bundle import unpack
from .emit import files, safe
from .export import FORMATS as OUT
from .export import export
from .importers import FORMATS, convert
from .ir import ImportProblem, WorkflowIR, identifier, unique
from .report import count

FILES = {".json", ".yml", ".yaml"}


def write(folder: Path, content: dict[str, str]) -> None:
    """Write the files of one workflow into a new folder. An existing file never changes."""
    root = folder.resolve()
    for name in content:
        path = root / name
        if not path.resolve().is_relative_to(root):  # a link in the folder cannot lead out of it
            raise ImportProblem(f"{name} is outside of {folder}")
        if path.exists():
            raise ImportProblem(f"{path} exists. Select a different --out")
    for name, text in content.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(text)


def sources(path: Path) -> Iterator[Path]:
    if path.is_dir():
        yield from (file for file in sorted(path.rglob("*")) if file.suffix.lower() in FILES and file.is_file() and not file.is_symlink())
    else:
        yield path


def _import(args: argparse.Namespace) -> int:
    pack = safe(args.pack_out)
    if not args.source.exists():
        raise ImportProblem(f"there is no {args.source}")
    if args.source.is_file() and args.source.suffix == ".zip":
        name, digest = unpack(args.source, args.out, write)
        print(f"{name}: the bundle is complete, sha256 {digest[:16]}\n  {args.out}/workflow.py")
        return _prove(args.out, args.check, args.dry_run)
    found: list[tuple[Path, WorkflowIR, dict[str, str]]] = []
    failed = 0
    for file in sources(args.source):
        try:
            found += [(file, flow, files(flow, draft.scrub, pack)) for flow, draft in convert(file.read_bytes(), file.name, args.source_format)]
        except ImportProblem as error:
            if not args.source.is_dir():
                raise
            failed += 1
            print(f"skipped {file.name}: {error}", file=sys.stderr)
    if not found:
        raise ImportProblem("no workflow found")
    names: set[str] = set()
    state = 0
    for file, flow, content in found:
        folder = args.out if len(found) == 1 and not args.source.is_dir() else args.out / unique(identifier(flow.name, "workflow").replace("_", "-"), names, "-")
        write(folder, content)
        rows = count(flow)
        print(f"{flow.name} ({flow.source_format}): {rows['nodes']} items, {rows['nodes'] - rows['manual']} converted, {rows['manual']} for a manual review\n  {folder}/workflow.py\n  {folder}/MIGRATION_REPORT.md")
        state = max(state, _prove(folder, args.check, args.dry_run))
    if len(found) > 1 or failed:
        rows_ = [count(flow) for _, flow, _ in found]
        total, open_ = sum(row["nodes"] for row in rows_), sum(row["manual"] for row in rows_)
        print(f"\n{len(found)} workflows, {total} items, {total - open_} converted, {open_} for a manual review" + (f". {failed} files are not workflows" if failed else ""))
    return state


def _prove(folder: Path, check: bool, dry: bool) -> int:
    """Start unop itself. The person who sits at the terminal accepts the workflow, never this program."""
    unop = [sys.executable, "-m", "unop.cli"]
    if check and (state := subprocess.run([*unop, "check", "workflow.py"], cwd=folder).returncode):
        return state
    return subprocess.run([*unop, "run", "workflow.py", "--dry-run", "--fixtures", "fixtures.json"], cwd=folder).returncode if dry else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="unop-import", description=__doc__, epilog="Also: unop-import formats, and unop-import export WORKFLOW --to FORMAT --out PATH")
    parser.add_argument("source", type=Path, metavar="FILE_OR_FOLDER", help="an export of a product, a folder of them, or a bundle of unop-import export")
    parser.add_argument("--out", type=Path, required=True, metavar="FOLDER", help="the folder for the new files. An existing file never changes")
    parser.add_argument("--from", dest="source_format", default="auto", choices=["auto", *FORMATS], metavar="FORMAT", help="default: auto. See unop-import formats")
    parser.add_argument("--check", action="store_true", help="also start 'unop check'")
    parser.add_argument("--dry-run", action="store_true", help="also start 'unop run --dry-run'. It asks you to accept the workflow")
    parser.add_argument("--pack-out", default="packs/imported.toml", metavar="PATH", help="the file for the connections, below --out")
    return parser


def _export_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="unop-import export", description="Write a unop workflow in a different format. It reads workflow.py and never starts it.")
    parser.add_argument("workflow", type=Path)
    parser.add_argument("--to", required=True, choices=list(OUT))
    parser.add_argument("--out", type=Path, required=True, metavar="PATH", help="the new file. An existing file never changes")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    try:
        if words[:1] == ["formats"]:
            print("Import\n" + "\n".join(f"  {row.name:<20} {row.files:<6} {row.title}" for row in FORMATS.values()))
            print("\nExport\n" + "\n".join(f"  {name:<20} {suffix:<6} {title}" for name, (suffix, title) in OUT.items()))
            return 0
        if words[:1] == ["export"]:
            args = _export_parser().parse_args(words[1:])
            open_ = export(args.workflow, args.to, args.out)
            print(f"{args.out}" + (f"\n{len(open_)} parts need a look:\n" + "\n".join(f"  {line}" for line in open_) if open_ else ": all parts are converted"))
            return 0
        return _import(_parser().parse_args(words))
    except (ImportProblem, ValueError, OSError) as error:
        print(f"unop-import: {re.sub(r'\s+', ' ', str(error))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
