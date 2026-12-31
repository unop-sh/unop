"""python -m unop_codeword new | clear"""

import argparse
import getpass
import sys
from pathlib import Path

from . import _opened, default_store, new


def main() -> int:
    parser = argparse.ArgumentParser(prog="unop_codeword", description="One-time codewords for unop approvals.")
    parser.add_argument("--store", type=Path, default=default_store())
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("new", help="Print a new codeword one time. The file keeps only its hash.")
    make.add_argument("--hours", type=float, default=8, help="time until the word expires. Default: 8")
    make.add_argument("--run", metavar="RUN_ID", help="the word is valid for this run only")
    make.add_argument("--own", action="store_true", help="type your own word")
    commands.add_parser("clear", help="Remove all codewords.")
    args = parser.parse_args()
    try:
        if args.command == "clear":
            with _opened(args.store) as data:
                data["words"] = []
            return 0
        word = new(getpass.getpass("New codeword: ") if args.own else None, hours=args.hours, run_id=args.run, store=args.store)
    except (OSError, ValueError) as error:
        print(f"unop_codeword: {error}", file=sys.stderr)
        return 1
    print("saved" if args.own else word)
    return 0


if __name__ == "__main__":
    sys.exit(main())
