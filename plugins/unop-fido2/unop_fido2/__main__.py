"""python -m unop_fido2 enroll | verify"""

import argparse
import asyncio
import base64
import os
import shlex
import subprocess
import sys
from pathlib import Path

from unop.defaults.approval import confirm

from . import (ALLOWED, KEY, KEY_TYPES, MAX_BYTES, NAMESPACE, NO_KEY, PRINCIPAL, PROGRAM, SshKeygen, _string, check, check_trusted,
               environment, full_path)


def read(path: Path) -> bytes:
    with path.open("rb") as file:
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path} is too large")
    return data


def public_key(path: Path) -> str:
    """Return the type and the base64 text of a public key of a hardware key."""
    fields = read(path).decode().split()
    if len(fields) < 2 or fields[0] not in KEY_TYPES or _string(base64.b64decode(fields[1], validate=True))[0] != fields[0].encode():
        raise ValueError(f"{path} is not the public key of a hardware security key")
    return f"{fields[0]} {fields[1]}"


def enroll(args: argparse.Namespace) -> None:
    """Make a key if necessary, then add one line to allowed_signers. Change or overwrite nothing."""
    allowed, key = full_path(args.allowed_signers), full_path(args.key)
    if not PRINCIPAL.fullmatch(args.principal):
        raise ValueError("the principal must be a name of letters, digits, and . _ @ + -")
    if not sys.stdin.isatty():
        raise ValueError("enroll needs a terminal")
    allowed.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_trusted(allowed if allowed.exists() else allowed.parent)
    if args.public_key:
        public = args.public_key
    else:
        public = key.with_name(key.name + ".pub")
        for path in (key, public):
            if os.path.lexists(path):
                raise ValueError(f"{path} exists and stays unchanged. Use --key for a new path, or --public-key to add an old key")
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        argv = [str(full_path(args.program)), "-t", args.type, "-f", str(key), "-C", "unop", "-O", "application=ssh:unop"]
        argv += ["-O", "resident"] if args.resident else []
        argv += ["-O", "verify-required"] if args.pin else []
        print(f"This command makes a key on the security key, and the files {key} and {public}:\n  {shlex.join(argv)}", flush=True)
        if subprocess.run(argv, env=environment(args.provider)).returncode:
            raise ValueError(NO_KEY)
    entry = f'{args.principal} namespaces="{NAMESPACE}" {public_key(public)}'
    old = allowed.read_text(encoding="utf-8") if allowed.exists() else ""
    if entry.split()[-1] in old.split():
        raise ValueError(f"this key is already in {allowed}. The file stays unchanged")
    print(f"This line goes to the end of {allowed}. The key can then approve actions as {args.principal}:\n  {entry}", flush=True)
    if not confirm("Add the line?"):
        raise ValueError(f"{allowed} stays unchanged. To add the key later, use --public-key {public}")
    with os.fdopen(os.open(allowed, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a", encoding="utf-8") as file:
        file.write(("\n" if old and not old.endswith("\n") else "") + entry + "\n")
    print("The key is registered.")


def main() -> int:
    parser = argparse.ArgumentParser(prog="unop_fido2", description="Hardware security keys for unop approvals.")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("enroll", help="Make a key, or take a public key, and add it to allowed_signers.")
    add.add_argument("--principal", required=True, help="your name in the approval journal")
    add.add_argument("--key", default=KEY, help=f"file of the new key. Default: {KEY}")
    add.add_argument("--public-key", type=Path, metavar="FILE", help="add this public key and make no new key")
    add.add_argument("--type", choices=("ed25519-sk", "ecdsa-sk"), default="ed25519-sk")
    add.add_argument("--resident", action="store_true", help="keep the key handle on the security key also")
    add.add_argument("--pin", action="store_true", help="the key needs its PIN for each signature")
    add.add_argument("--provider", help="FIDO2 library for ssh-keygen")
    test = commands.add_parser("verify", help="Check a signature file for a digest. Exit code 1: not good.")
    test.add_argument("digest")
    test.add_argument("signature", type=Path)
    test.add_argument("--require-pin", action="store_true")
    for command in (add, test):
        command.add_argument("--allowed-signers", default=ALLOWED, help=f"Default: {ALLOWED}")
        command.add_argument("--program", default=PROGRAM, help=f"path of ssh-keygen. Default: {PROGRAM}")
    args = parser.parse_args()
    try:
        if args.command == "enroll":
            enroll(args)
        else:
            verifier = SshKeygen(args.allowed_signers, args.program)
            principal, signature = asyncio.run(check(args.digest, read(args.signature), verifier, args.require_pin))
            print(f"principal {principal}\nsignature sha256:{signature}")
    except (OSError, ValueError) as error:
        print(f"unop_fido2: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
