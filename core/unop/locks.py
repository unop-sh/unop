"""An exclusive lock on an open file, between processes. The system releases it when the process ends."""

import errno
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

RETRY_S = 0.02

if sys.platform == "win32":
    import msvcrt

    PLACE = 1 << 30  # Windows locks bytes, also against a read. This byte is after the end of each file that unop locks

    def _region(file: IO[Any], mode: int) -> None:
        fd = file.fileno()
        before = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, PLACE, os.SEEK_SET)
        try:
            msvcrt.locking(fd, mode, 1)
        finally:
            os.lseek(fd, before, os.SEEK_SET)

    def acquire(file: IO[Any], *, wait: bool = True) -> bool:
        """Return False if a different open file has the lock and wait is False."""
        while True:
            try:
                _region(file, msvcrt.LK_NBLCK)
                return True
            except OSError as error:
                if error.errno not in (0, errno.EACCES, errno.EDEADLK):  # 0: Wine
                    raise
                if not wait:
                    return False
                time.sleep(RETRY_S)

    def release(file: IO[Any]) -> None:
        _region(file, msvcrt.LK_UNLCK)
else:
    import fcntl

    def acquire(file: IO[Any], *, wait: bool = True) -> bool:
        """Return False if a different open file has the lock and wait is False."""
        try:
            fcntl.flock(file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            return True
        except BlockingIOError:
            return False

    def release(file: IO[Any]) -> None:
        fcntl.flock(file, fcntl.LOCK_UN)


@contextmanager
def held(path: Path) -> Iterator[None]:
    """Create the lock file if it is absent, and wait for its lock."""
    with open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+", encoding="utf-8") as file:
        acquire(file)
        try:
            yield
        finally:
            release(file)
