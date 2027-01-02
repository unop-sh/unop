"""unop sign: make and check signed receipts of runs."""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from unop import policy, storage
from unop.journal import Journal

from . import RUNTIME, SignError, check_journal, sign, signer, verify, write


def new_key(path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    with Path(f"{path}.pub").open("xb") as file:
        file.write(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    print(f"created {path} (private: do not copy it) and {path}.pub (give it to each person who verifies)")


def _settings(**given: str | None) -> dict[str, Any]:
    chosen = {key: value for key, value in given.items() if value}
    table = policy.plugin_table(policy.load_operator_layers(policy.operator_policy_paths()), "sign")
    return chosen or dict(table)


def _journal() -> Journal:
    if not storage.exists(RUNTIME):
        raise SignError(f"no journal in {RUNTIME.resolve()}. Use the directory where you started the run")
    return storage.journal(RUNTIME)


def _sign(args: argparse.Namespace) -> None:
    journal = _journal()
    try:
        receipt = sign(journal, args.run_id, signer(_settings(key=args.key)))
    finally:
        journal.close()
    path = Path(args.out) if args.out else RUNTIME / "receipts" / f"{args.run_id}.json"
    write(receipt, path)
    print(f"signed {path}: {len(receipt['events'])} events")  # type: ignore[arg-type]


def _verify(args: argparse.Namespace) -> None:
    receipt = json.loads(Path(args.verify).read_text(encoding="utf-8"))
    facts = verify(receipt, signer(_settings(public_key=args.public_key)))
    if args.journal:
        journal = _journal()
        try:
            events = check_journal(journal, facts["run_id"])
        finally:
            journal.close()
        if events[:facts["events"]] != receipt["events"]:
            raise SignError("the journal and the receipt have different events")
        facts["journal"] = "same" if len(events) == facts["events"] else f"{len(events) - facts['events']} new events after the receipt"
    print(json.dumps({"valid": True, **facts}, indent=2, ensure_ascii=False))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-sign", description=__doc__)
    parser.add_argument("run_id", nargs="?", help="sign this run")
    parser.add_argument("--key", metavar="FILE", help="private Ed25519 key. Default: [plugins.sign] in the operator policy")
    parser.add_argument("--out", metavar="FILE", help="default: .runtime/receipts/RUN_ID.json")
    parser.add_argument("--verify", metavar="RECEIPT", help="check a receipt. It needs no journal")
    parser.add_argument("--public-key", metavar="FILE", help="the public key that you trust")
    parser.add_argument("--journal", action="store_true", help="with --verify: also compare the journal in this directory")
    parser.add_argument("--new-key", metavar="FILE", help="make a key pair: FILE and FILE.pub")
    args = parser.parse_args(argv)
    if sum(map(bool, (args.run_id, args.verify, args.new_key))) != 1:
        parser.error("use one of: RUN_ID, --verify RECEIPT, --new-key FILE")
    try:
        if args.new_key:
            new_key(Path(args.new_key))
        elif args.verify:
            _verify(args)
        else:
            _sign(args)
    except (SignError, LookupError, OSError, ValueError, policy.PolicyError) as error:
        print(f"unop-sign: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
