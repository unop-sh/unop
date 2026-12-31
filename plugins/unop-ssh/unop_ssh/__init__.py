"""SSH ConnectionDriver. It uses the ssh program and the ssh configuration of the operator."""

import asyncio
import os
import re
import tempfile
from collections.abc import Sequence
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Request, Response, Risk
from unop.defaults.secrets import Redactor

# The remote shell reads the command. These characters cannot start a second command, a substitution, or a glob.
PARENT = re.compile(r"(?<![\w.])\.\.(?![\w.])")  # a path such as /var/log/../../etc leaves the permitted prefix
SAFE = re.compile(r"[A-Za-z0-9_@%+=:,./ -]+")
MAX_OUTPUT = 1024 * 1024


class SshDriver:
    """One operation: EXEC. The target is ssh://user@host:port/command. The body is exit_code, stdout, stderr."""

    idempotent = False  # a command can have its effect two times
    operations = ("EXEC",)

    def __init__(self, *, program: str = "ssh", options: Sequence[str] = ()) -> None:
        self._program = program
        self._options = list(options)

    def canonicalize(self, raw: Request) -> Request:
        command = raw.target.partition("://")[2].partition("/")[2]
        if raw.op.upper() != "EXEC":
            raise BlockedRequest(f"{raw.connection}: the ssh operation is EXEC")
        if raw.args:
            raise BlockedRequest(f"{raw.connection}: unknown argument {sorted(raw.args)[0]}. EXEC has none: put the complete command in the path, "
                                 "for example \"systemctl status nginx\"")
        if not raw.target.startswith("ssh://"):
            raise BlockedRequest(f"{raw.connection}: base_url must start with ssh://, for example ssh://ops@host")
        try:
            urlsplit(raw.target).port
        except ValueError as error:
            raise BlockedRequest(f"{raw.connection}: {error}") from None
        if not SAFE.fullmatch(command) or PARENT.search(command):
            raise BlockedRequest(f"{raw.connection}: the command is empty, or has a shell character or a '..' path")
        return raw._replace(op="EXEC")

    def classify(self, req: Request) -> Risk:
        return "mutate"  # the driver cannot know that a command only reads. The operator can lower the gate

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        parts = urlsplit(req.target.partition("://")[0] + "://" + req.target.partition("://")[2].partition("/")[0])
        command = req.target.partition("://")[2].partition("/")[2]
        destination = f"{parts.username}@{parts.hostname}" if parts.username else str(parts.hostname)
        base = [self._program, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", *self._options]
        base += ["-p", str(parts.port)] if parts.port else []
        key = None
        clean = Redactor([secret or ""]).redact  # before a cut: the kernel cannot find a part of the key
        try:
            if secret:
                descriptor, key = tempfile.mkstemp()  # mode 0600
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    file.write(secret.rstrip("\n") + "\n")
                base += ["-i", key, "-o", "IdentitiesOnly=yes"]
            # Exit code 255 does not show if the command started. A probe before the command gives that evidence.
            code, _, error = await self._execute([*base, "--", destination, "true"], timeout_s)
            if code != 0:
                raise BlockedRequest(f"no ssh session with {destination}: {clean(error).strip()[-300:]}")
            code, output, error = await self._execute([*base, "--", destination, command], timeout_s)
        finally:
            if key:
                os.unlink(key)
        if code in (None, 255):
            return Response("", "unknown", code, clean(error))
        cut = {"truncated": True} if max(len(output), len(error)) > MAX_OUTPUT else {}
        return Response("", "applied", code, {"exit_code": code, "stdout": clean(output)[:MAX_OUTPUT], "stderr": clean(error)[:MAX_OUTPUT], **cut})

    async def _execute(self, argv: list[str], timeout_s: float) -> tuple[int | None, str, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as error:
            raise BlockedRequest(f"cannot start the program {self._program}: {error.strerror}. Install the OpenSSH client, or set program in [plugins.ssh]") from None
        try:
            output, error_, _ = await asyncio.wait_for(asyncio.gather(_read(process.stdout, MAX_OUTPUT), _read(process.stderr, MAX_OUTPUT), process.wait()), timeout_s)
        except TimeoutError:
            return None, "", f"no result in {timeout_s} s"
        finally:  # also when the run is killed
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode, output.decode(errors="replace"), error_.decode(errors="replace")


async def _read(stream: asyncio.StreamReader | None, limit: int) -> bytes:
    """Read to the end, and keep a little more than limit at most. A program can write without an end."""
    kept = bytearray()
    while stream and (part := await stream.read(65536)):
        if len(kept) <= limit:
            kept += part
    return bytes(kept)
