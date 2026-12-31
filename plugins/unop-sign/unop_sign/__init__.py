"""Signed receipts of runs. A receipt contains the hash chain of the journal events, and the signature of its last hash."""

import asyncio
import base64
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from unop import storage
from unop.contracts import Json
from unop.journal import Journal
from unop.manifest import digest
from unop.verify import LogError
from unop.verify import check_chain
from unop.verify import check_journal as check_journal

FORMAT = "unop-receipt/1"
SignError = LogError  # the receipt or the chain is wrong, or the signer did not work
RUNTIME = Path(".runtime")
FINAL = {"run.SUCCEEDED", "run.FAILED", "run.KILLED", "run.ROLLED_BACK", "run.ROLLBACK_FAILED"}
COMMAND_S = 120


class Signer(Protocol):
    """Another package can give one: Signer objects are parameters of sign() and verify()."""

    def sign(self, message: bytes) -> bytes: ...
    def verify(self, message: bytes, signature: bytes) -> None:
        """Raise SignError if the signature is wrong."""


class Ed25519:
    """key: the file of the private key, to sign. public_key: the file of the public key, to verify. Both are PEM."""

    def __init__(self, key: str = "", public_key: str = "") -> None:
        self._key, self._public = key, public_key

    def sign(self, message: bytes) -> bytes:
        if not self._key:
            raise SignError("set key in [plugins.sign], or use --key. 'unop sign --new-key FILE' makes one")
        path = Path(self._key).expanduser()
        if path.stat().st_mode & 0o077:
            raise SignError(f"other users can read {path}. Use chmod 600")
        key = serialization.load_pem_private_key(path.read_bytes(), None)
        if not isinstance(key, Ed25519PrivateKey):
            raise SignError(f"{path} is not an Ed25519 key")
        return key.sign(message)

    def verify(self, message: bytes, signature: bytes) -> None:
        if not self._public:  # the receipt cannot name the key that proves it
            raise SignError("set public_key in [plugins.sign], or use --public-key")
        key = serialization.load_pem_public_key(Path(self._public).expanduser().read_bytes())
        if not isinstance(key, Ed25519PublicKey):
            raise SignError(f"{self._public} is not an Ed25519 public key")
        try:
            key.verify(signature, message)
        except InvalidSignature:
            raise SignError("the signature is wrong, or it is from another key") from None


class Command:
    """An external program, for example cosign or the client of a KMS. It replaces {message} and {signature} with file paths.

    sign writes the signature to {signature}, or to its standard output. verify exits with 0 only for a correct signature.
    """

    def __init__(self, sign: Sequence[str] = (), verify: Sequence[str] = ()) -> None:
        self._sign, self._verify = sign, verify

    def _run(self, command: Sequence[str], message: bytes, signature: bytes | None) -> bytes:
        if not command:
            raise SignError("set sign_command and verify_command in [plugins.sign]")
        with tempfile.TemporaryDirectory() as folder:
            files = {"{message}": Path(folder, "message"), "{signature}": Path(folder, "signature")}
            files["{message}"].write_bytes(message)
            if signature is not None:
                files["{signature}"].write_bytes(signature)
            words = []
            for word in command:
                for name, path in files.items():
                    word = word.replace(name, str(path))
                words.append(word)
            done = subprocess.run(words, capture_output=True, timeout=COMMAND_S, stdin=subprocess.DEVNULL)
            if done.returncode:
                raise SignError(f"{command[0]} exited with {done.returncode}: {done.stderr.decode(errors='replace')[-300:]}")
            return files["{signature}"].read_bytes() if files["{signature}"].exists() else done.stdout

    def sign(self, message: bytes) -> bytes:
        if not (signature := self._run(self._sign, message, None)):
            raise SignError(f"{self._sign[0]} gave no signature")
        return signature

    def verify(self, message: bytes, signature: bytes) -> None:
        self._run(self._verify, message, signature)


def signer(settings: Mapping[str, Any]) -> Signer:
    """The signer of the table [plugins.sign]."""
    if unknown := settings.keys() - {"key", "public_key", "sign_command", "verify_command"}:
        raise SignError(f"unknown keys in [plugins.sign]: {', '.join(sorted(unknown))}")
    if settings.keys() & {"sign_command", "verify_command"}:
        return Command(settings.get("sign_command", ()), settings.get("verify_command", ()))
    return Ed25519(settings.get("key", ""), settings.get("public_key", ""))


def _message(run_id: str, count: int, head: str) -> bytes:
    return f"{FORMAT}\n{run_id}\n{count}\n{head}\n".encode()


def sign(journal: Journal, run_id: str, by: Signer) -> dict[str, Json]:
    """Check the journal of a run and return its receipt."""
    events = check_journal(journal, run_id)
    head = check_chain(run_id, events)
    run = journal.run(run_id)
    requests: dict[str, Json] = {row["call_id"]: json.loads(journal.unpack(dict(row))["request"]) for row in journal.connection.execute(
        "SELECT c.call_id, c.request FROM tool_calls c JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ?", (run_id,))}
    signature = base64.b64encode(by.sign(_message(run_id, len(events), head))).decode()
    return {"format": FORMAT, "run_id": run_id, "workflow": run["workflow_id"], "events": list(events), "requests": requests,
            "head": head, "signature": signature}


def verify(receipt: Mapping[str, Any], by: Signer) -> dict[str, Any]:
    """Check the chain, the requests, and the signature. Return the facts that the signature covers."""
    try:
        if receipt["format"] != FORMAT:
            raise SignError(f"unknown format {receipt['format']!r}")
        run_id, events = receipt["run_id"], receipt["events"]
        head = check_chain(run_id, events)
        by.verify(_message(run_id, len(events), head), base64.b64decode(receipt["signature"], validate=True))
        digests = {event["payload"]["call"]: event["payload"]["request_digest"] for event in events if "request_digest" in event["payload"]}
        if {call_id: digest("request", request) for call_id, request in receipt["requests"].items()} != digests:
            raise SignError("a request in the receipt was changed")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise SignError(f"this is not a correct receipt: {type(error).__name__}: {error}") from error
    states = [event["type"] for event in events if event["type"].startswith("run.") and event["type"] != "run.acquired"]
    return {"run_id": run_id, "state": states[-1].removeprefix("run."), "events": len(events), "calls": len(digests), "head": head,
            "code_digest": events[0]["payload"].get("code_digest"),
            "approvals": [{"actor": event["payload"]["actor"], "decision": event["type"].removeprefix("approval."), "at": event["at"]}
                          for event in events if event["type"].startswith("approval.") and event["payload"].get("actor")]}


def write(receipt: Mapping[str, Json], path: Path) -> None:
    """Replace the file in one operation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    part.write_text(json.dumps(receipt, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    part.replace(path)


class ReceiptSink:
    """events = ["sign"]: write .runtime/receipts/RUN_ID.json at the end of each run, and again after a rollback."""

    def __init__(self, **settings: Any) -> None:
        self._signer = signer(settings)

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        if event_type in FINAL:
            await asyncio.to_thread(self._write, str(payload["run_id"]))

    def _write(self, run_id: str) -> None:
        journal = storage.journal(RUNTIME)
        try:
            write(sign(journal, run_id, self._signer), RUNTIME / "receipts" / f"{run_id}.json")
        finally:
            journal.close()
