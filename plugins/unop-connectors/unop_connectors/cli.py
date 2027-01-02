"""unop-connectors: show the presets, and copy some of them into one pack of your own."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from . import names, read, text


def _body(name: str) -> str:
    """The comments and the connection of a preset, without its description. The first comment has the same text."""
    return "\n".join(line for line in text(name).splitlines() if not line.startswith("description = ")).replace("\n\n\n", "\n").rstrip() + "\n"


def pack(chosen: Sequence[str]) -> str:
    """One file with a copy of each preset. It works without this package."""
    parts = ["# A connection pack for several workflows. Make the methods and paths smaller, and set each {placeholder}.\n"
             "# In config.toml of a workflow, above the first [table]: packs = [\"PATH OF THIS FILE\"]. See 'unop docs packs'.\n"]
    return "\n".join([*parts, *map(_body, dict.fromkeys(chosen))])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-connectors", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="the presets")
    listing.add_argument("--json", action="store_true")
    commands.add_parser("show", help="the TOML file of one preset").add_argument("name")
    init = commands.add_parser("init-pack", help="copy presets into one pack file")
    init.add_argument("names", nargs="+", metavar="NAME")
    init.add_argument("--output", type=Path, default=Path("packs/shared.toml"), help="default: packs/shared.toml. An existing file is not changed")
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            rows = {name: read(name) for name in names()}
            print(json.dumps(rows, indent=2) if args.json else "\n".join(f"{name:<16} {row['description']}" for name, row in rows.items()))
        elif args.command == "show":
            print(text(args.name), end="")
        else:
            content = pack(args.names)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as file:  # never replace a file of the person
                file.write(content)
            print(f"{args.output}: {', '.join(dict.fromkeys(args.names))}\nNext: edit it, then write packs = [...] in config.toml. See 'unop docs packs'")
    except FileExistsError:
        print(f"unop-connectors: {args.output} exists. It did not change. Select a different --output", file=sys.stderr)
        return 1
    except (LookupError, OSError) as error:
        print(f"unop-connectors: {error.args[0] if isinstance(error, LookupError) else error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
