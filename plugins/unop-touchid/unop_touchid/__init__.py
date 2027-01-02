"""Touch ID on macOS as an ApprovalDriver. One prompt for one action, and nothing is cached.

The system program /usr/bin/swift runs helper.swift from source, thus no built program is kept on the disk. (The other way,
osascript with its Objective-C bridge, crashes in a reply of LocalAuthentication on macOS 27.) The text goes to the helper as
data on stdin. Only an answer with the nonce and the digest of this request counts. All else is no decision.
"""

import asyncio
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from unop import system
from unop.contracts import Action
from unop.defaults.approval import describe

MACOS = sys.platform == "darwin"
HELPER = Path(__file__).with_name("helper.swift")
MAX_OUTPUT = 4096
KEPT = ("HOME", "USER", "LOGNAME", "TMPDIR", "SYSTEMROOT", "TEMP", "TMP")  # the last three: a verifier on Windows
REASONS = {"-1": "the finger did not match", "-4": "the system closed the prompt", "-5": "this Mac has no password",
           "-6": "Touch ID is not available", "-7": "no finger is enrolled", "-8": "Touch ID is locked. Unlock it with your password",
           "-12": "no Touch ID keyboard is paired", "-13": "the Touch ID keyboard is not connected",
           "-1004": "a prompt is not permitted here", "no-screen": "your user does not have the screen of this Mac"}


def _cut(text: str, limit: int) -> str:
    """Quote the text as ASCII, so that no control or bidirectional character is left. If it is too long, say so."""
    quoted = json.dumps(text)
    return quoted if len(quoted) <= limit else f"{quoted[:limit]} [CUT: the terminal has all]"


def prompt(action: Action) -> str:
    """The text of the window. macOS writes '"swift-frontend" is trying to ' before it."""
    request = action.request
    return "\n".join([f"approve one unop action.\nStep: {_cut(action.step_id, 60)}", f"Operation: {_cut(request.op, 40)}",
                      f"Target: {_cut(request.target, 160)}", f"Undo: {'yes' if action.undo else 'IRREVERSIBLE'}",
                      f"Digest: {_cut(action.digest[:16], 40)}"])


async def _run(argv: Sequence[str], stdin: str, timeout_s: float) -> str | None:
    """Return stdout, or None if the program fails, writes too much, or is too slow. No program stays after a cancel."""
    environment = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"} | {name: os.environ[name] for name in KEPT if name in os.environ}
    try:
        process = await asyncio.create_subprocess_exec(*argv, cwd="/", env=environment, stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE, **system.GROUP)
    except OSError as error:
        _say(f"{argv[0]} did not start: {type(error).__name__}")
        return None
    assert process.stdin and process.stdout
    output = b""
    try:
        async with asyncio.timeout(timeout_s):
            process.stdin.write(stdin.encode())
            process.stdin.close()
            while len(output) <= MAX_OUTPUT and (chunk := await process.stdout.read(MAX_OUTPUT + 1)):
                output += chunk
            if len(output) <= MAX_OUTPUT and await process.wait() == 0:
                return output.decode(errors="replace").replace("\r\n", "\n")  # print() on Windows writes \r\n
    except (TimeoutError, ConnectionError):
        pass
    finally:
        system.stop_tree(process.pid)
        await process.wait()
    return None


async def _no_person() -> str | None:
    """Say why nobody can answer a window here, or return None."""
    if not MACOS:
        return "Touch ID needs macOS. This system is not macOS"
    if any(name in os.environ for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
        return "this is an SSH session"
    service = os.environ.get("XPC_SERVICE_NAME", "0")
    if service != "0" and not service.startswith("application."):  # launchd sets the label of a job here
        return "this is a launchd job"
    if await _run(["/bin/launchctl", "managername"], "", 10) != "Aqua\n":
        return "this is not a desktop session"
    if not await _run(["/usr/bin/xcode-select", "-p"], "", 10):  # without the tools, /usr/bin/swift opens an install window
        return "the Command Line Tools are not installed. Install them: xcode-select --install"
    return None


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class TouchIdApprovalDriver:
    def __init__(self, *, allow_password: bool = False, timeout_s: int = 120, verifier: Sequence[str] | None = None) -> None:
        if type(allow_password) is not bool:
            raise ValueError("allow_password must be true or false")
        if type(timeout_s) is not int or not 1 <= timeout_s <= 600:
            raise ValueError("timeout_s must be a whole number from 1 to 600")
        if verifier is not None and not (isinstance(verifier, list) and verifier and all(isinstance(part, str) for part in verifier)
                                         and Path(verifier[0]).is_absolute()):
            raise ValueError("verifier must be a list: the absolute path of a program, then its arguments")
        self._allow_password, self._timeout_s, self._verifier = allow_password, timeout_s, verifier
        self._one = asyncio.Lock()  # two windows at the same time: a finger for one could approve the other
        self._receipts: dict[str, str] = {}

    def principal(self, digest: str) -> str | None:
        return system.user()

    async def ask(self, action: Action) -> bool | None:
        async with self._one:
            self._receipts.pop(action.digest, None)
            _say(f"\nTouch ID approval needed:\n{describe(action)}\n  digest  {json.dumps(action.digest)}")
            if self._verifier is None and (reason := await _no_person()):
                _say(f"No Touch ID prompt: {reason}. The run waits.")
                return None
            answer = await self._answer(action)
            if time.time() >= action.expires_at:
                _say("The action is expired, thus it is refused.")
                return False
            if answer is not None:
                self._receipts[action.digest] = self._evidence(action.digest, answer)
            return answer

    async def _answer(self, action: Action) -> bool | None:
        limit = min(self._timeout_s, action.expires_at - time.time())
        if limit <= 0:
            return None
        nonce = secrets.token_hex(16)
        question = json.dumps({"nonce": nonce, "digest": action.digest, "reason": prompt(action),
                               "allow_password": self._allow_password, "timeout_s": limit})
        output = await _run(self._verifier or ["/usr/bin/swift", str(HELPER)], question, limit)
        start = f"{nonce} {action.digest} "
        if output == f"{start}granted\n":
            return True
        if output == f"{start}denied\n":
            return False
        code = re.fullmatch(r"none ([a-z0-9-]{1,20})\n", output.removeprefix(start)) if output and output.startswith(start) else None
        _say(f"No decision: {REASONS.get(code[1], f'code {code[1]}') if code else 'no valid answer in time'}. The run waits.")
        return None

    def _evidence(self, digest: str, answer: bool) -> str:
        method = "verifier" if self._verifier else "deviceOwnerAuthentication" + ("" if self._allow_password else "WithBiometrics")
        moment = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return f"{'granted' if answer else 'denied'} method={method} user={system.user()} time={moment} digest={digest}"[:300]

    def receipt(self, digest: str) -> str | None:
        """The evidence for the last answer about exactly this digest, one time."""
        return self._receipts.pop(digest, None)
