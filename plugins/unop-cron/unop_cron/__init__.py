"""TriggerDrivers: a 5-field cron schedule, and changes in a directory. Start them with 'unop listen'."""

import asyncio
import os
import re
import stat
import sys
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from unop.contracts import Dispatch

MONTHS = {name: number for number, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DAYS = {name: number for number, name in enumerate("sun mon tue wed thu fri sat".split())}
FIELDS: tuple[tuple[str, int, int, Mapping[str, int]], ...] = (
    ("minute", 0, 59, {}), ("hour", 0, 23, {}), ("day of month", 1, 31, {}), ("month", 1, 12, MONTHS), ("day of week", 0, 7, DAYS))
MAX_DAYS = 366 * 9  # 29 February can be 8 years away
NAP_S = 30.0  # a computer that slept, or a changed clock, is seen after this time
MAX_FILES = 100_000


def _field(text: str, name: str, low: int, high: int, names: Mapping[str, int]) -> frozenset[int]:
    def number(item: str) -> int:
        value = names.get(item.lower(), int(item) if re.fullmatch(r"\d{1,2}", item, re.A) else -1)
        if not low <= value <= high:
            raise ValueError(f"cron {name}: {item!r} is not between {low} and {high}")
        return value

    found: set[int] = set()
    for part in text.split(","):
        span, slash, step = part.partition("/")
        if slash and not re.fullmatch(r"[1-9]\d?", step, re.A):
            raise ValueError(f"cron {name}: wrong step in {part!r}")
        first, dash, last = span.partition("-")
        start, end = (low, high) if span == "*" else (number(first), number(last) if dash else high if slash else number(first))
        if start > end:
            raise ValueError(f"cron {name}: {part!r} goes backwards")
        found.update(range(start, end + 1, int(step or 1)))
    return frozenset(found)


class Schedule:
    """minute hour day-of-month month day-of-week. If both day fields are restricted, one match is sufficient."""

    def __init__(self, text: str, zone: tzinfo) -> None:
        parts = text.split()
        if len(parts) != 5:
            raise ValueError("a cron schedule has 5 fields: minute hour day-of-month month day-of-week")
        self._minutes, self._hours, self._days, self._months, weekdays = (
            _field(part, *field) for part, field in zip(parts, FIELDS))
        self._weekdays = frozenset(day % 7 for day in weekdays)
        self._each_hour = parts[1].startswith("*")
        self._either = not parts[2].startswith("*") and not parts[4].startswith("*")
        self._zone = zone
        self.after(time.time())  # a schedule that never comes is an error now, not after a year

    def _day(self, local: datetime) -> bool:
        day, weekday = local.day in self._days, local.isoweekday() % 7 in self._weekdays
        return local.month in self._months and ((day or weekday) if self._either else (day and weekday))

    def _due(self, local: datetime) -> bool:
        return self._day(local) and local.hour in self._hours and local.minute in self._minutes

    def after(self, seconds: float) -> datetime:
        """Return the first time after this one.

        Clock changes: a fixed hour that the clock skips runs directly after the change, and a repeated fixed hour runs one time.
        """
        moment = datetime.fromtimestamp(seconds // 60 * 60 + 60, UTC)
        end = moment + timedelta(days=MAX_DAYS)
        while moment < end:
            local = moment.astimezone(self._zone)
            if self._due(local) and (self._each_hour or local.fold == 0):
                return local
            if not self._each_hour:
                before = (moment - timedelta(minutes=1)).astimezone(self._zone).replace(tzinfo=None) + timedelta(minutes=1)
                while before < local.replace(tzinfo=None):  # the clock went forward: look at the skipped minutes
                    if self._due(before):
                        return local
                    before += timedelta(minutes=1)
            same = self._day(local) and local.hour in self._hours
            moment += timedelta(minutes=1 if same else 60 - local.minute)
        raise ValueError("this cron schedule never comes")


class CronTrigger:
    """trigger = "cron" with [plugins.cron] schedule = "0 9 * * mon-fri"."""

    def __init__(self, *, schedule: str, timezone: str = "UTC") -> None:
        try:
            zone = ZoneInfo(timezone)
        except (OSError, ValueError, LookupError) as error:
            raise ValueError(f"unknown timezone {timezone!r}. Example: Europe/Berlin") from error
        self._text, self._schedule = schedule, Schedule(schedule, zone)

    async def listen(self, dispatch: Dispatch) -> None:
        """Runs never overlap. A time that passes during a run is skipped."""
        while True:
            due = self._schedule.after(time.time())
            print(f"cron: the next run is at {due.isoformat()}", file=sys.stderr, flush=True)
            while (left := due.timestamp() - time.time()) > 0:
                await asyncio.sleep(min(left, NAP_S))
            await dispatch({"schedule": self._text, "time": due.isoformat()})


class Mark(NamedTuple):
    modified: int
    size: int
    inode: int


class WatchTrigger:
    """trigger = "watch" with [plugins.watch] path = "inbox". One run for each file that is created, modified, or deleted."""

    def __init__(self, *, path: str, pattern: str = "*", interval_s: float = 2.0, existing: bool = False) -> None:
        if not isinstance(interval_s, (int, float)) or not 0.05 <= interval_s <= 86400:
            raise ValueError("interval_s must be between 0.05 and 86400")
        if not path or not pattern:
            raise ValueError("path and pattern must not be empty")
        self._root, self._pattern, self._interval_s, self._existing = Path(path), pattern, float(interval_s), existing

    def _files(self, directory: Path) -> Iterator[tuple[str, Mark]]:
        """Hidden names and symbolic links are not used: .runtime changes during each run, and a link can leave the directory."""
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield from self._files(Path(entry.path))
                        continue
                    found = entry.stat(follow_symlinks=False)
                except FileNotFoundError:  # deleted during the scan
                    continue
                name = Path(entry.path).relative_to(self._root).as_posix()
                if stat.S_ISREG(found.st_mode) and fnmatchcase(name, self._pattern):
                    yield name, Mark(found.st_mtime_ns, found.st_size, found.st_ino)

    def _scan(self) -> dict[str, Mark]:
        files: dict[str, Mark] = {}
        try:
            for name, mark in self._files(self._root):
                files[name] = mark
                if len(files) > MAX_FILES:
                    raise OSError(f"{self._root} has more than {MAX_FILES} files. Use a smaller directory")
        except FileNotFoundError:
            if not self._root.is_dir():  # for example, a disk that is not connected: do not report each file as deleted
                raise OSError(f"{self._root} is not a directory") from None
            return self._scan()
        return files

    async def listen(self, dispatch: Dispatch) -> None:
        """Report a file after two equal scans, thus not in the middle of a copy. Runs never overlap."""
        known = {} if self._existing else await asyncio.to_thread(self._scan)
        last = dict(known)
        while True:
            now = await asyncio.to_thread(self._scan)
            for name in sorted(now.keys() | known.keys()):
                mark = now.get(name)
                if mark == known.get(name) or mark != last.get(name):
                    continue
                change = "deleted" if mark is None else "modified" if name in known else "created"
                if mark is None:
                    del known[name]
                else:
                    known[name] = mark
                await dispatch({"path": name, "file": str((self._root / name).absolute()), "change": change})
            last = now
            await asyncio.sleep(self._interval_s)
