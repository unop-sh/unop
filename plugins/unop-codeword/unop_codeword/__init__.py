"""One-time codewords as an ApprovalDriver. The file has only salted scrypt hashes.

Each word approves one action, one time. The file also keeps used words until they expire, so a second use of a
word is not a wrong attempt. Too many wrong attempts remove all words.
"""

import asyncio
import contextlib
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from unop import locks, system
from unop.contracts import Action
from unop.defaults.approval import describe

VARIABLE = "UNOP_CODEWORD"
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L
MIN_LENGTH = 8


def default_store() -> Path:
    return Path.home() / ".config/unop/codewords.json"


def _hash(word: str, salt: str) -> str:
    return hashlib.scrypt(word.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024).hex()


@contextlib.contextmanager
def _opened(path: Path) -> Iterator[dict[str, Any]]:
    """Read, change, and replace the store under a lock. Two processes cannot use the same word."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locks.held(path.with_suffix(".lock")):
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"wrong": 0, "words": []}
        data["words"] = [word for word in data["words"] if word["expires_at"] > time.time()]
        yield data
        descriptor, name = tempfile.mkstemp(dir=path.parent)  # mode 0600
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)


def new(word: str | None = None, *, hours: float = 8, run_id: str | None = None, store: Path | None = None) -> str:
    """Add a word and return it. This is the only time that the clear text exists."""
    word = (word or "-".join("".join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(3))).strip()
    if len(word) < MIN_LENGTH:
        raise ValueError(f"a codeword needs {MIN_LENGTH} characters or more")
    salt = secrets.token_hex(16)
    with _opened(store or default_store()) as data:
        if any(hmac.compare_digest(_hash(word, old["salt"]), old["hash"]) for old in data["words"]):
            raise ValueError("this codeword exists. Use a different word")
        data["words"].append({"salt": salt, "hash": _hash(word, salt), "expires_at": time.time() + hours * 3600,
                              "run_id": run_id, "used_for": None})
        data["wrong"] = 0
    return word


def spend(word: str, action: Action, attempts: int, store: Path) -> Literal["ok", "used", "wrong", "locked"]:
    """Use the word for this action. The word is spent before the caller gets 'ok'."""
    with _opened(store) as data:
        found = None
        for item in data["words"]:  # no early exit: the time does not show which word matched
            if hmac.compare_digest(_hash(word, item["salt"]), item["hash"]):
                found = item
        if found and found["used_for"]:
            return "used"
        if found and found["run_id"] in (None, action.run_id):
            found["used_for"], data["wrong"] = action.digest, 0
            return "ok"
        data["wrong"] += 1
        if data["wrong"] < attempts:
            return "wrong"
        data["words"], data["wrong"] = [], 0
        return "locked"


class CodewordDriver:
    def __init__(self, *, store: str | None = None, attempts: int = 5) -> None:
        if attempts < 1:
            raise ValueError("attempts must be 1 or more")
        self._store = Path(store).expanduser() if store else None
        self._attempts = attempts

    def principal(self, digest: str) -> str | None:
        """A codeword does not say who has it. The person who typed it is the user of this process."""
        return system.user()

    async def ask(self, action: Action) -> bool | None:
        return await asyncio.to_thread(self._ask, action)

    def _ask(self, action: Action) -> bool | None:
        store = self._store or default_store()
        self._say(f"\nCodeword needed:\n{describe(action)}")
        try:
            with _opened(store) as data:
                available = any(not word["used_for"] and word["run_id"] in (None, action.run_id) for word in data["words"])
            if not available:
                self._say("No valid codeword exists. Make one: python -m unop_codeword new")
                return None
            if sys.stdin.isatty():
                word = getpass.getpass("Codeword (empty: decide later): ").strip()
            else:
                word = os.environ.pop(VARIABLE, "").strip()  # one word approves one action
            if not word:
                return None
            result = spend(word, action, self._attempts, store)
        except EOFError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            self._say(f"The codeword file is not usable: {type(error).__name__}")
            return None
        self._say({"ok": "Codeword accepted.", "used": "This codeword was used before.", "wrong": "Wrong codeword.",
                   "locked": "Too many wrong codewords. All codewords are removed, and the action is denied."}[result])
        return True if result == "ok" else False if result == "locked" else None

    @staticmethod
    def _say(text: str) -> None:
        print(text, file=sys.stderr, flush=True)
