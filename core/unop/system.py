"""The differences between POSIX and Windows: the user, process groups, the end of a process tree, and the system policy file."""

import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

WINDOWS = sys.platform == "win32"
# Ctrl-C in the terminal does not reach a child of its own group.
GROUP: dict[str, Any] = {"creationflags": 0x200} if WINDOWS else {"start_new_session": True}  # 0x200: CREATE_NEW_PROCESS_GROUP


def inside(root: Path, path: str) -> Path:
    """A file below root. The name can come from a variable of a run, thus from a person who cannot read the files of this user."""
    found = Path(os.path.abspath(root / path))
    if not found.is_relative_to(os.path.abspath(root)):
        raise ValueError(f"{path} is outside the workflow directory. Copy the file into {root}, or put a link to it there")
    return found


def user() -> str:
    """The system user, not a value that the environment can change."""
    if sys.platform == "win32":
        return f"user:{os.getlogin()}"
    return f"uid:{os.getuid()}"


def stop_tree(pid: int, *, force: bool = True) -> None:
    """Stop a process that started with GROUP, and its children. force=False: ask first, as with Ctrl-C."""
    if sys.platform == "win32":
        if force:
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            subprocess.run([str(taskkill), "/T", "/F", "/PID", str(pid)], capture_output=True)
        else:
            with contextlib.suppress(OSError):  # it ended, or it has no console
                os.kill(pid, signal.CTRL_BREAK_EVENT)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: EPERM if only a zombie is left
        os.killpg(pid, signal.SIGKILL if force else signal.SIGINT)


def policy_file() -> Path:
    """Only an administrator can write here. On Windows, each user can make a directory in C:\\ and in ProgramData."""
    return Path(os.environ.get("ProgramFiles", r"C:\Program Files"), "unop", "policy.toml") if WINDOWS else Path("/etc/unop/policy.toml")
