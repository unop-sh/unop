"""The touch of a FIDO2 security key as an ApprovalDriver, with the ssh-keygen program of OpenSSH.

The key signs the UTF-8 text of `action.digest`, without a newline, in the namespace `unop-approval-v1` (PROTOCOL.sshsig).
`ssh-keygen -Y verify` does not require a touch: it accepts software keys and signatures without the user-presence flag.
Thus `_parse` reads the flag, and ssh-keygen then verifies the same bytes. The flag is a part of the signed data.
"""

import asyncio
import base64
import contextlib
import hashlib
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import NamedTuple, Protocol, runtime_checkable

from unop.contracts import Action
from unop.defaults.approval import describe

NAMESPACE = "unop-approval-v1"
KEY_TYPES = ("sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")
PRESENT, VERIFIED = 0x01, 0x04  # the flags of sk-api.h: a touch, and a PIN or a fingerprint
MAX_BYTES = 16 * 1024
TOUCH_S, VERIFY_S = 120, 20
ARMOR = re.compile(rb"-----BEGIN SSH SIGNATURE-----\r?\n([A-Za-z0-9+/=\r\n]+)-----END SSH SIGNATURE-----\r?\n?")
PRINCIPAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,99}")  # a name, not a pattern

# A fixed path: a changed PATH does not select a different verifier.
PROGRAM = r"C:\Windows\System32\OpenSSH\ssh-keygen.exe" if sys.platform == "win32" else "/usr/bin/ssh-keygen"
KEY, ALLOWED = "~/.config/unop/fido2_key", "~/.config/unop/allowed_signers"
NO_KEY = ("ssh-keygen made no signature or key. Connect the security key. Some builds of ssh-keygen have no FIDO2 support, for "
          "example the one of macOS: then set `program` to a different OpenSSH, or `provider` to a FIDO2 library")


class Signature(NamedTuple):
    blob: bytes; key_type: str; flags: int


@runtime_checkable
class Verifier(Protocol):
    async def verify(self, digest: str, signature: bytes) -> str | None:
        """Return the name of the signer if the armored signature is valid for this digest. Else None."""


def full_path(text: str) -> Path:
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{text!r} must be an absolute path or start with ~")
    return path


def check_trusted(path: Path) -> None:
    """Refuse a path that a different user can write or replace."""
    if sys.platform == "win32":
        return  # shortcut: no check of Windows or macOS access lists, add it when the core has a helper for them
    for item in {path, *path.parents, path.resolve(), *path.resolve().parents}:
        info = item.stat()
        sticky = stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX
        if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022 and not sticky:
            raise ValueError(f"{path} is not safe: a different user can change {item}. Correct its owner, or run chmod go-w")


def environment(provider: str | None) -> dict[str, str]:
    """SSH_SK_PROVIDER, SSH_SK_HELPER, SSH_ASKPASS, and SSH_AUTH_SOCK can redirect ssh-keygen. Only the operator setting counts."""
    kept = {name: value for name, value in os.environ.items() if not name.upper().startswith("SSH_")}
    return kept | {"SSH_ASKPASS_REQUIRE": "never"} | ({"SSH_SK_PROVIDER": provider} if provider else {})


async def _run(argv: list[str], text: str, env: dict[str, str], timeout_s: float) -> bytes | None:
    """Return stdout, or None for a different exit code than 0. Prompts and errors go to the terminal."""
    process = await asyncio.create_subprocess_exec(*argv, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    assert process.stdin and process.stdout
    try:
        async with asyncio.timeout(timeout_s):
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(text.encode())
                await process.stdin.drain()
            process.stdin.close()
            try:
                await process.stdout.readexactly(MAX_BYTES + 1)
                raise ValueError("ssh-keygen wrote too much output")
            except asyncio.IncompleteReadError as end:
                return end.partial if await process.wait() == 0 else None
    finally:
        # shortcut: ssh-sk-helper can blink until its own timeout. Its signature is lost. A process group would lose the terminal
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()  # first SIGTERM: ssh-keygen then switches the echo of the terminal on again
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), 2)
            finally:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()


class SshKeygen:
    """The default Verifier."""

    def __init__(self, allowed_signers: str = ALLOWED, program: str = PROGRAM) -> None:
        self._allowed, self._program = full_path(allowed_signers), full_path(program)

    async def verify(self, digest: str, signature: bytes) -> str | None:
        check_trusted(self._allowed)
        with tempfile.TemporaryDirectory() as folder:  # mode 0700
            file = Path(folder, "sig")
            file.write_bytes(signature)
            common = ["-s", str(file), "-f", str(self._allowed)]
            found = await _run([str(self._program), "-Y", "find-principals", *common], "", environment(None), VERIFY_S)
            names = re.split(r"[,\r\n]+", (found or b"").decode(errors="replace"))
            name = next((name for name in names if PRINCIPAL.fullmatch(name)), None)
            if name is None:
                return None
            argv = [str(self._program), "-Y", "verify", "-n", NAMESPACE, "-I", name, *common]
            return name if await _run(argv, digest, environment(None), VERIFY_S) is not None else None


def _string(data: bytes) -> tuple[bytes, bytes]:
    """Split one length-prefixed string (RFC 4251) from the data."""
    end = 4 + int.from_bytes(data[:4])
    if len(data) < 4 or len(data) < end:
        raise ValueError("the signature is damaged")
    return data[4:end], data[end:]


def _parse(armored: bytes) -> Signature:
    """Read one signature of a hardware key. Refuse all else."""
    match = ARMOR.fullmatch(armored) if len(armored) <= MAX_BYTES else None
    if not match:
        raise ValueError("this is not an SSH signature")
    blob = base64.b64decode(re.sub(rb"[\r\n]", b"", match[1]), validate=True)
    if blob[:10] != b"SSHSIG\0\0\0\1":
        raise ValueError("this is not an SSH signature of version 1")
    key, rest = _string(blob[10:])
    namespace, rest = _string(rest)
    _, rest = _string(rest)  # reserved
    _, rest = _string(rest)  # hash algorithm: ssh-keygen checks it
    signature, end = _string(rest)
    key_type = _string(key)[0]
    signature_type, rest = _string(signature)
    _, tail = _string(rest)
    if namespace != NAMESPACE.encode():
        raise ValueError(f"the namespace of the signature is not {NAMESPACE}")
    if key_type.decode(errors="replace") not in KEY_TYPES or signature_type != key_type:
        raise ValueError("the signature is not from a hardware security key")
    if end or len(tail) != 5:  # one byte of flags and a counter of 4 bytes
        raise ValueError("the signature is damaged")
    return Signature(blob, key_type.decode(), tail[0])


async def check(digest: str, armored: bytes, verifier: Verifier, require_pin: bool = False) -> tuple[str, str]:
    """Return the principal and the sha256 of the binary signature. Raise ValueError if the signature is not good."""
    signature = _parse(armored)
    if not signature.flags & PRESENT:
        raise ValueError("the signature has no proof of a touch")
    if require_pin and not signature.flags & VERIFIED:
        raise ValueError("the signature has no proof of a PIN")
    clean = b"-----BEGIN SSH SIGNATURE-----\n" + base64.encodebytes(signature.blob) + b"-----END SSH SIGNATURE-----\n"
    principal = await verifier.verify(digest, clean)
    if principal is None or not PRINCIPAL.fullmatch(principal):
        raise ValueError("the signature is not valid for this digest and the allowed signers")
    return principal, hashlib.sha256(signature.blob).hexdigest()


class Fido2ApprovalDriver:
    def __init__(self, *, key: str = KEY, allowed_signers: str = ALLOWED, program: str = PROGRAM, provider: str | None = None,
                 require_pin: bool = False, verifier: Verifier | None = None) -> None:
        if verifier is not None and not isinstance(verifier, Verifier):
            raise ValueError("verifier must be an object with the method verify. A policy file cannot set it")
        self._key, self._program, self._provider, self._require_pin = full_path(key), full_path(program), provider, require_pin
        self._verifier = verifier or SshKeygen(allowed_signers, program)
        self._receipts: dict[str, str] = {}
        self._one = asyncio.Lock()  # one question at a time: a touch must belong to the action on the screen

    async def ask(self, action: Action) -> bool | None:
        """Only a good signature gives True. All else gives None: a wrong key or no touch is not a decision to deny."""
        async with self._one:
            self._receipts.pop(action.digest, None)
            if not sys.stdin.isatty():
                self._say("A security key needs a terminal. The run waits.")
                return None
            self._say(f"\nTouch needed:\n{describe(action)}\n  digest  {action.digest}\n"
                      "Touch the security key to approve. To decide later, do not touch it.")
            try:
                self._check_time(action)
                if not self._key.exists():
                    raise ValueError(f"{self._key} does not exist. Make a key: python -m unop_fido2 enroll")
                argv = [str(self._program), "-Y", "sign", "-f", str(self._key), "-n", NAMESPACE]
                armored = await _run(argv, action.digest, environment(self._provider), TOUCH_S)
                if armored is None:
                    raise ValueError(NO_KEY)
                principal, signature = await check(action.digest, armored, self._verifier, self._require_pin)
                self._check_time(action)
            except TimeoutError:
                self._say("No approval: the time is over.")
                return None
            except (OSError, ValueError) as error:
                self._say(f"No approval: {error}")
                return None
            self._receipts[action.digest] = f"principal={principal} signature=sha256:{signature}"
            self._say(f"Approved by {principal}.")
            return True

    def principal(self, digest: str) -> str | None:
        """The principal of the key that signed. Before the signature, nobody knows it."""
        found = re.match(r"principal=(\S+) ", self._receipts.get(digest, ""))
        return found[1] if found else None

    def receipt(self, digest: str) -> str | None:
        """The evidence for the approval journal: the signer and the digest of the signature."""
        return self._receipts.get(digest)

    @staticmethod
    def _check_time(action: Action) -> None:
        if time.time() >= action.expires_at:
            raise ValueError("the approval request is expired")

    @staticmethod
    def _say(text: str) -> None:
        print(text, file=sys.stderr, flush=True)
