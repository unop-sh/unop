"""The numbers of GET /metrics, from the journal of each workspace. After a restart, the journal gives the same numbers again."""

import sqlite3
import threading
import time
from collections.abc import Mapping

from unop_ui.metrics import Counter, Family, Histogram, Sample

from .workspace import Workspace, Workspaces

ENDED = ("run.SUCCEEDED", "run.FAILED", "run.ROLLED_BACK")
STEP = 20_000  # events for each read


class Measure:
    def __init__(self, spaces: Workspaces) -> None:
        self._spaces = spaces
        self._lock = threading.Lock()
        self._seq = dict.fromkeys(spaces.all, 0)
        self._runs = Counter("workspace", "workflow", "state")
        self._steps = Counter("workspace", "workflow", "step")
        self._exec, self._wait = Histogram("workspace", "workflow"), Histogram("workspace", "workflow")

    def _look(self, name: str, item: Workspace) -> None:
        """Count the events that are new since the last read."""
        while rows := item.changes(self._seq[name], STEP):
            for row in rows:
                self._seq[name] = row["seq"]
                place = name, row["workflow"]
                if row["type"].startswith("attempt."):
                    self._steps.add(*place, row["step"])
                elif row["type"] != "run.RUNNING" or row["new"]:  # a resume is no new run
                    self._runs.add(*place, row["type"].removeprefix("run."))
                if row["type"] in ENDED and row["first"]:
                    for histogram, value in ((self._exec, row["exec_ms"]), (self._wait, row["wait_ms"])):
                        if value is not None:
                            histogram.add(*place, ms=value)

    def families(self, laptops: int | None) -> list[Family]:
        up, now = [], []
        with self._lock:
            for name, item in self._spaces.all.items():
                try:
                    self._look(name, item)
                    now += [(name, row) for row in item.active()]
                    halted = item.halted()
                except sqlite3.Error:  # one broken journal must not hide the other workspaces
                    up.append(Sample({"workspace": name}, 0))
                    continue
                up.append(Sample({"workspace": name}, 1))
                now.append((name, {"state": "HALTED", "count": int(halted)}))
            totals = self._runs.samples(), self._steps.samples(), self._exec.samples(), self._wait.samples()

        def labels(name: str, row: Mapping[str, object]) -> dict[str, str]:
            return {"workspace": name, "workflow": str(row["workflow"])}

        def count(state: str) -> list[Sample]:
            return [Sample(labels(name, row), row["count"]) for name, row in now if row["state"] == state] or [Sample({}, 0)]

        idle = [Sample(labels(name, row), max(time.time() - row["last"], 0)) for name, row in now if row["state"] == "RUNNING"]
        return [
            Family("unop_runs_total", "counter", "Runs that came to a state. RUNNING: runs that started", totals[0]),
            Family("unop_runs_waiting_approval", "gauge", "Runs that wait for a decision now", count("WAITING_APPROVAL")),
            Family("unop_runs_needs_operator", "gauge", "Runs that a person must settle now", count("NEEDS_OPERATOR")),
            Family("unop_runs_running", "gauge", "Runs in the state RUNNING now", count("RUNNING")),
            Family("unop_run_idle_seconds", "gauge", "The longest time without an event of a run that is RUNNING. A large value: the run is stuck", idle),
            Family("unop_step_failures_total", "counter", "Attempts of a step that failed", totals[1]),
            Family("unop_run_exec_ms", "histogram", "Working time of the ended runs in milliseconds", totals[2]),
            Family("unop_run_wait_ms", "histogram", "Time that the ended runs waited for a person, in milliseconds", totals[3]),
            Family("unop_workspace_halted", "gauge", "1: all work in this workspace is stopped", [Sample({"workspace": name}, row["count"]) for name, row in now if row["state"] == "HALTED"]),
            Family("unop_workspace_up", "gauge", "0: the journal of this workspace gives an error", up),
            *([] if laptops is None else [Family("unop_active_remote_sessions", "gauge", "Leases of remote computers that are active now", [Sample({}, laptops)])])]
