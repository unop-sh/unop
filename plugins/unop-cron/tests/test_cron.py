import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import unop_cron
from unop.plugins import discover
from unop_cron import CronTrigger, Schedule, WatchTrigger


def times(text: str, start: str, count: int = 1, zone: str = "UTC") -> list[str]:
    schedule = Schedule(text, ZoneInfo(zone))
    moment = datetime.fromisoformat(start).replace(tzinfo=ZoneInfo(zone))
    found = []
    for _ in range(count):
        moment = schedule.after(moment.timestamp())
        found.append(moment.strftime("%Y-%m-%d %H:%M"))
    return found


@pytest.mark.parametrize("text, start, expected", [
    ("* * * * *", "2026-12-25 10:00:30", ["2026-12-25 10:01", "2026-12-25 10:02"]),
    ("*/20 * * * *", "2026-12-25 10:05", ["2026-12-25 10:20", "2026-12-25 10:40", "2026-12-25 11:00"]),
    ("0 9 * * mon-fri", "2026-12-25 09:00", ["2026-12-28 09:00"]),
    ("0 0 1 jan *", "2026-01-01 00:00", ["2027-01-01 00:00"]),
    ("5,10-12 23 31 * *", "2026-12-31 23:10", ["2026-12-31 23:11", "2026-12-31 23:12", "2027-01-31 23:05"]),
    ("0 0 29 2 *", "2096-03-01 00:00", ["2104-02-29 00:00"]),  # 2100 is not a leap year
    ("0 12 13 * 5", "2026-12-12 00:00", ["2026-12-13 12:00", "2026-12-18 12:00"]),  # one of the two days
    ("0 12 * * 7", "2026-12-25 00:00", ["2026-12-27 12:00"]),
    ("0 12 */2 * 1", "2026-12-25 00:00", ["2027-01-11 12:00"]),  # a day field with * is not a restriction: both must match
    ("10/25 0 * * *", "2026-12-25 00:00", ["2026-12-25 00:10", "2026-12-25 00:35", "2026-12-26 00:10"]),
])
def test_schedule(text: str, start: str, expected: list[str]) -> None:
    assert times(text, start, len(expected)) == expected


def test_clock_changes() -> None:
    berlin = "Europe/Berlin"
    assert times("30 2 * * *", "2026-03-28 03:00", 2, berlin) == ["2026-03-29 03:00", "2026-03-30 02:30"]  # 02:30 does not exist
    assert times("30 2 * * *", "2026-10-24 03:00", 2, berlin) == ["2026-10-25 02:30", "2026-10-26 02:30"]  # 02:30 exists two times
    assert times("30 * * * *", "2026-10-25 01:00", 4, berlin) == [f"2026-10-25 {hour}" for hour in ("01:30", "02:30", "02:30", "03:30")]
    assert times("30 * * * *", "2026-03-29 01:00", 2, berlin) == ["2026-03-29 01:30", "2026-03-29 03:30"]
    assert times("15 2 * * *", "2026-10-03 03:00", 1, "Australia/Lord_Howe") == ["2026-10-04 02:30"]  # a change of 30 minutes


@pytest.mark.parametrize("text", ["", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "5-1 * * * *",
                                  "*/0 * * * *", "a * * * *", "1,, * * * *", "-1 * * * *", "0 0 30 2 *", "@daily", "٣ * * * *"])
def test_wrong_schedule(text: str) -> None:
    with pytest.raises(ValueError):
        CronTrigger(schedule=text)


@pytest.mark.parametrize("zone", ["Mars/Base", "../etc/passwd", "/etc/localtime", ""])
def test_wrong_zone(zone: str) -> None:
    with pytest.raises(ValueError, match="timezone"):
        CronTrigger(schedule="* * * * *", timezone=zone)


def test_cron_does_not_overlap_and_skips_missed_times(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [datetime(2026, 12, 25, 10, 0, 1, tzinfo=ZoneInfo("UTC")).timestamp()]
    seen: list[Any] = []

    async def sleep(seconds: float) -> None:
        clock[0] += seconds

    async def dispatch(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        seen.append(payload["time"][11:16])
        clock[0] += 150  # the run takes more than two intervals
        if len(seen) == 2:
            raise KeyboardInterrupt
        return {}

    monkeypatch.setattr(unop_cron.time, "time", lambda: clock[0])
    monkeypatch.setattr(unop_cron.asyncio, "sleep", sleep)
    trigger = CronTrigger(schedule="* * * * *")
    with pytest.raises(KeyboardInterrupt):
        trigger.listen(dispatch).send(None)
    assert seen == ["10:01", "10:04"]


async def watch(root: Path, script: Any, **settings: Any) -> list[tuple[str, str]]:
    """Run the trigger while the script changes files."""
    seen: list[tuple[str, str]] = []

    async def dispatch(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        assert payload["file"] == str(root / payload["path"])
        seen.append((payload["change"], payload["path"]))
        return {}

    task = asyncio.create_task(WatchTrigger(path=str(root), interval_s=0.05, **settings).listen(dispatch))
    await asyncio.sleep(0.15)
    await script(seen)
    await asyncio.sleep(0.3)
    task.cancel()
    return seen


async def until(seen: list[Any], count: int) -> None:
    for _ in range(200):
        if len(seen) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(seen)


def test_watch(tmp_path: Path) -> None:
    (tmp_path / "old.csv").write_text("old")

    async def script(seen: list[Any]) -> None:
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub/new.csv").write_text("1")
        (tmp_path / "skip.txt").write_text("1")
        (tmp_path / ".runtime").mkdir()
        (tmp_path / ".runtime/x.csv").write_text("1")
        (tmp_path / "link.csv").symlink_to("/etc/passwd")
        (tmp_path / "loop").symlink_to(tmp_path)
        await until(seen, 1)
        (tmp_path / "old.csv").write_text("changed")
        await until(seen, 2)
        (tmp_path / "old.csv").unlink()
        await until(seen, 3)

    assert asyncio.run(watch(tmp_path, script, pattern="*.csv")) == [
        ("created", "sub/new.csv"), ("modified", "old.csv"), ("deleted", "old.csv")]


def test_watch_waits_for_the_end_of_a_copy_and_uses_existing_files(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("old")

    async def script(seen: list[Any]) -> None:
        await until(seen, 1)
        with (tmp_path / "big").open("w") as file:
            for _ in range(15):
                file.write("x")
                file.flush()
                await asyncio.sleep(0.02)
            assert seen == [("created", "a")]
        await until(seen, 2)

    assert asyncio.run(watch(tmp_path, script, existing=True)) == [("created", "a"), ("created", "big")]


def test_watch_refuses_a_lost_directory(tmp_path: Path) -> None:
    async def script(seen: list[Any]) -> None:
        raise AssertionError

    with pytest.raises(OSError, match="not a directory"):
        asyncio.run(WatchTrigger(path=str(tmp_path / "absent")).listen(script))  # type: ignore[arg-type]


@pytest.mark.parametrize("settings", [{}, {"path": ""}, {"path": "x", "interval_s": 0}, {"path": "x", "interval_s": "2"}, {"path": "x", "other": 1}])
def test_wrong_watch_settings(settings: dict[str, Any]) -> None:
    with pytest.raises((TypeError, ValueError)):
        WatchTrigger(**settings)


FLOW = '''# /// script
# dependencies = ["unop"]
# [tool.unop]
# name = "sample"
# trigger = "watch"
# [tool.unop.plugins.watch]
# path = "inbox"
# interval_s = 0.1
# ///
from unop import Workflow
wf = Workflow()

@wf.step("work")
async def work(ctx):
    return ctx.vars["event"]["path"]
'''


def test_cli_listen(tmp_path: Path) -> None:
    (tmp_path / "inbox").mkdir()
    (tmp_path / "workflow.py").write_text(FLOW)
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    subprocess.run([sys.executable, "-c", "import pathlib\nfrom unop import manifest, policy\nm = manifest.load(pathlib.Path('workflow.py'))\n"
                    "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))"], cwd=tmp_path, env=env, check=True)
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "listen", "workflow.py"], cwd=tmp_path, env=env, text=True,
                               stderr=subprocess.PIPE)
    try:
        assert process.stderr and "listening" in process.stderr.readline()
        time.sleep(0.5)
        (tmp_path / "inbox/a; touch pwned.csv").write_text("1")
        line = process.stderr.readline()
        assert "SUCCEEDED" in line, line
    finally:
        process.terminate()  # a background shell job ignores SIGINT
        process.communicate(timeout=20)
    run = subprocess.run([sys.executable, "-m", "unop.cli", "replay", line.split()[0], "--json"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert json.loads(run.stdout)["output"] == "a; touch pwned.csv" and not (tmp_path / "pwned.csv").exists()


def test_the_entry_points() -> None:
    assert {discover()[name].value for name in ("trigger:cron", "trigger:watch")} == {"unop_cron:CronTrigger", "unop_cron:WatchTrigger"}
