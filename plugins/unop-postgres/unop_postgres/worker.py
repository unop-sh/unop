"""unop-worker: take jobs from the queue of the storage plugin, and do each one with the unop command in its own process.

A worker keeps nothing. If it stops, its leases end and a different worker continues the runs with 'unop resume'. The journal
decides if a call can be sent again: thus a crash cannot send a mutation two times.
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO, Any, NamedTuple

from unop import hooks, runtime, storage, system
from unop.contracts import Job, JobState, WorkQueue

RUNTIME = Path(".runtime")
ENDED = ("SUCCEEDED", "FAILED", "ROLLED_BACK")
NOT_ACCEPTED = 77
POLL_S = 0.5
STOP_S = 10.0


class Work(NamedTuple):
    job: Job
    child: subprocess.Popen[str]
    out: IO[str]
    err: IO[str]


class Worker:
    def __init__(self, queue: WorkQueue, slots: int, lease_s: float, cli: Sequence[str] = hooks.CLI) -> None:
        self.queue, self.slots, self.lease_s, self.cli = queue, slots, lease_s, cli
        self.name = f"{socket.gethostname()}:{os.getpid()}"
        self.active: dict[str, Work] = {}
        self.stopped = threading.Event()
        self._renewed = time.monotonic()

    def start(self, job: Job) -> None:
        words = ["resume", job.run_id, "--json"] if job.run_state else ["run", job.workflow, "--json", "--run-id", job.run_id, "--vars", "-"]
        out, err = tempfile.TemporaryFile("w+", encoding="utf-8"), tempfile.TemporaryFile("w+", encoding="utf-8")
        child = subprocess.Popen([*self.cli, *words], stdin=subprocess.PIPE, stdout=out, stderr=err, text=True, encoding="utf-8", **system.GROUP)
        assert child.stdin
        try:
            child.stdin.write("" if job.run_state else json.dumps(dict(job.vars)))
            child.stdin.close()
        except BrokenPipeError:  # the command refused its arguments
            pass
        self.active[job.run_id] = Work(job, child, out, err)

    def _end(self, work: Work) -> None:
        """Read the result. Without one, the process died: the lease ends, and that counts as a crash."""
        work.out.seek(0)
        work.err.seek(0)
        lines = work.err.read().strip().splitlines()
        note = lines[-1][-300:] if lines else ""
        try:
            state = json.loads(work.out.read())["state"]
        except (ValueError, KeyError, TypeError):
            state = None
        work.out.close()
        work.err.close()
        new: JobState | None = None
        if state in ENDED:
            new, note = "DONE", ""
        elif state and state != "RUNNING":
            new, note = "WAITING", ""
        elif "has a live owner" in note or "'unop kill --all' closed" in note or "postgres: " in note:
            new = "READY"  # a different process has the run now, the workspace is closed, or the database had no answer
        elif work.child.returncode > 0 and not work.job.run_state:
            new = "REFUSED"
            if work.child.returncode == NOT_ACCEPTED:
                note = f"the operator did not accept this version: unop check {work.job.workflow} --accept"
        if new:
            self.queue.finish(work.job, new, note)
        self.say(f"{work.job.run_id}  {state or new or 'no result'}  {note}".rstrip())

    @staticmethod
    def say(text: str) -> None:
        print(f"unop-worker: {text}", file=sys.stderr, flush=True)

    def tick(self) -> bool:
        """One round. Return True if a job started."""
        for run_id, work in list(self.active.items()):
            if work.child.poll() is not None:
                del self.active[run_id]
                self._end(work)
        if self.active and time.monotonic() - self._renewed > self.lease_s / 3:
            for work in list(self.active.values()):
                if not self.queue.renew(work.job, self.lease_s):
                    self.say(f"{work.job.run_id}  the lease is lost")
                    self._stop([self.active.pop(work.job.run_id)])
            self._renewed = time.monotonic()
        if self.stopped.is_set() or len(self.active) >= self.slots or (job := self.queue.claim(self.name, self.lease_s)) is None:
            return False
        if not self.active:
            self._renewed = time.monotonic()
        if job.run_state in ENDED:
            return self.queue.finish(job, "DONE")
        self.start(job)
        return True

    def _stop(self, works: Sequence[Work]) -> None:
        for work in works:
            system.stop_tree(work.child.pid, force=False)
        end = time.monotonic() + STOP_S
        for work in works:
            try:
                work.child.wait(max(end - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                system.stop_tree(work.child.pid)
                work.child.wait()

    def run(self, once: bool = False) -> None:
        """Work until stopped is set. once: until no job can start and none is active."""
        failed_at: float | None = None
        try:
            while not self.stopped.is_set():
                try:
                    started = self.tick()
                    failed_at = None
                except storage.StorageError as error:
                    now = time.monotonic()
                    if failed_at is None:
                        self.say(str(error))
                    failed_at = failed_at or now
                    if self.active and now - self._renewed > self.lease_s:  # a different worker can have these jobs now
                        self.say("no database for the time of a lease: the active runs stop")
                        self._stop(list(self.active.values()))
                        self.active.clear()
                    started = False
                if once and not started and not self.active and failed_at is None:
                    return
                if not started:
                    self.stopped.wait(POLL_S)
        finally:
            works = list(self.active.values())
            self._stop(works)
            for work in works:  # the next worker continues these runs now, not after the end of the lease
                self.queue.finish(work.job, "READY", "the worker stopped")


def _queue() -> WorkQueue:
    driver: Any = storage.driver()
    if driver is None:
        raise storage.StorageError('a queue needs storage = "postgres" in the operator policy. See the README of unop-postgres')
    queue: WorkQueue = driver.queue(RUNTIME)
    return queue


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-worker", description="Do the jobs of a queue. Several workers on several computers can use the same queue.")
    parser.add_argument("--root", type=Path, default=Path(), help="workspace directory, with the same path on each computer. Default: this directory")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Do jobs until Ctrl-C.")
    start.add_argument("--slots", type=int, default=4, help="runs at the same time. Default: 4")
    start.add_argument("--lease", type=float, default=30, metavar="SECONDS", help="time after which a different worker takes the job of a dead worker. Default: 30")
    start.add_argument("--once", action="store_true", help="stop when there is no job")
    add = commands.add_parser("add", help="Put one run in the queue. Print its run ID.")
    add.add_argument("workflow")
    add.add_argument("--vars", default="{}", metavar="JSON", help="the ctx.vars values, as one JSON object")
    show = commands.add_parser("list", help="Print the newest jobs, one JSON object for each line.")
    show.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    try:
        os.chdir(args.root)
        if args.command == "add":
            path, values = Path(args.workflow), json.loads(args.vars)
            if not path.resolve().is_relative_to(Path.cwd()) or not path.is_file():
                raise ValueError(f"{path} is not a file of this workspace")
            if not isinstance(values, dict):
                raise ValueError("--vars must be a JSON object")
            run_id = runtime.new_run_id()
            _queue().put(run_id, path.resolve().relative_to(Path.cwd()).as_posix(), values)
            print(run_id)
        elif args.command == "list":
            for row in _queue().jobs(args.limit):
                print(json.dumps(row))
        else:
            if args.slots < 1 or not 3 <= args.lease <= 86400:  # False for nan
                raise ValueError("--slots must be 1 or more, and --lease 3 to 86400 seconds")
            worker = Worker(_queue(), args.slots, args.lease)
            for number in (signal.SIGINT, signal.SIGTERM):
                signal.signal(number, lambda *_: worker.stopped.set())
            worker.say(f"{worker.name} is ready")
            worker.run(args.once)
        return 0
    except (OSError, ValueError, storage.StorageError) as error:
        print(f"unop-worker: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
