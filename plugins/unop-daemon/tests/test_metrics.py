"""GET /metrics: the numbers agree with the journal, and the text agrees with the format of Prometheus."""

import re
import sys
from pathlib import Path
from typing import Any

import pytest
from unop_ui.metrics import BUCKETS_MS, Counter, Family, Histogram, Sample, render

sys.path.insert(0, str(Path(__file__).parent))
from test_daemon import ASK, ECHO, Box, box, wait  # noqa: E402, F401

SCRAPE = "scrape-0123456789-0123456789-0123456789"
LINE = re.compile(r'([a-z_]+)(?:\{((?:[a-z_]+="(?:[^"\\\n]|\\["\\n])*",?)*)\})? (-?[0-9.e+-]+|\+Inf)')


def numbers(text: str) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    """Read the text as Prometheus does. Each line must have the correct form, and each number must be there one time."""
    found: dict[tuple[str, frozenset[tuple[str, str]]], float] = {}
    types: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("# TYPE "):
            _, _, name, kind = line.split(" ")
            assert name not in types and kind in ("counter", "gauge", "histogram")
            types[name] = kind
        elif not line.startswith("# HELP "):
            assert (match := LINE.fullmatch(line)), line
            key = match[1], frozenset(re.findall(r'([a-z_]+)="((?:[^"\\]|\\.)*)"', match[2] or ""))
            assert key not in found and (match[1] in types or re.sub("_(bucket|sum|count)$", "", match[1]) in types), line
            found[key] = float(match[3])
    assert text.endswith("\n")
    return found


def test_the_numbers_come_from_the_journal(box: Box) -> None:  # noqa: F811
    for name, body in (("echo", ECHO), ("ask", ASK), ("bad", 'raise ValueError("no")')):
        box.write(name, body)
    (box.config / "daemon.toml").write_text('metrics_token_ref = "env://SCRAPE"\n')
    box.env["SCRAPE"] = SCRAPE
    box.start()

    def scrape() -> dict[Any, float]:
        reply = box.send("GET", "/metrics", auth=f"Bearer {SCRAPE}")
        assert reply.status == 200 and reply.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        return numbers(reply.data.decode())

    def value(name: str, **labels: str) -> float | None:
        return scrape().get((name, frozenset(({"workspace": "default"} | labels).items())))

    assert scrape()["unop_runs_needs_operator", frozenset()] == 0 and not (box.root / ".runtime").exists()  # a scrape makes no journal
    for _ in range(2):
        box.until(box.run("echo/workflow.py"), "SUCCEEDED")
    box.until(box.run("bad/workflow.py"), "FAILED")
    ask = box.run("ask/workflow.py")
    [item] = wait(lambda: box.send("GET", "/api/approvals").data)
    assert value("unop_runs_waiting_approval", workflow="ask") == 1 and value("unop_runs_total", workflow="ask", state="RUNNING") == 1
    box.send("POST", f"/api/approvals/{item['approval_id']}", {"grant": True})
    box.until(ask, "SUCCEEDED")
    found = scrape()
    base = ("workspace", "default")

    def total(state: str, workflow: str) -> float | None:
        return found.get(("unop_runs_total", frozenset({base, ("workflow", workflow), ("state", state)})))

    assert [total(*pair) for pair in (("SUCCEEDED", "echo"), ("RUNNING", "echo"), ("FAILED", "bad"), ("WAITING_APPROVAL", "ask"), ("RUNNING", "ask"))] == [2, 2, 1, 1, 1]
    assert found["unop_step_failures_total", frozenset({base, ("workflow", "bad"), ("step", "work")})] == 1
    assert found["unop_run_exec_ms_count", frozenset({base, ("workflow", "echo")})] == found["unop_run_exec_ms_bucket", frozenset({base, ("workflow", "echo"), ("le", "+Inf")})] == 2
    assert found["unop_run_wait_ms_sum", frozenset({base, ("workflow", "ask")})] > 0
    assert found["unop_active_remote_sessions", frozenset()] == 0
    lease = box.send("POST", "/api/sessions", {"label": "laptop"}).data
    assert scrape()["unop_active_remote_sessions", frozenset()] == 1
    audit = box.send("GET", "/api/audit").data
    assert [(row["type"], row["workflow"], row["run_id"]) for row in audit] == [("approval.GRANTED", "ask", ask)] and audit[0]["actor"] and audit[0]["at"] > 0
    box.send("DELETE", f"/api/sessions/{lease['session_id']}")
    assert scrape() == found  # a second read counts nothing again
    done = box.send("GET", "/api/runs").data[-1]["run_id"]
    box.send("POST", f"/api/runs/{done}/rollback", {})
    box.until(done, "ROLLED_BACK")
    found = scrape()
    assert total("ROLLED_BACK", "echo") == 1 and found["unop_run_exec_ms_count", frozenset({base, ("workflow", "echo")})] == 2  # one run, one duration
    box.stop()
    box.start()
    assert {key: number for key, number in scrape().items()} == found  # the journal gives the same numbers after a restart


def test_who_can_read_them(box: Box) -> None:  # noqa: F811
    box.env |= {"SCRAPE": SCRAPE, "VERA": "vera-0123456789-0123456789-0123456789"}
    (box.config / "daemon.toml").write_text('metrics_token_ref = "env://SCRAPE"\n[users.vera]\ntoken_ref = "env://VERA"\nrole = "viewer"\n')
    box.start()
    assert box.send("GET", "/metrics", auth="").status == 401 and box.send("GET", "/metrics", auth="Bearer wrong").status == 401
    assert box.send("GET", "/metrics", auth=f"Bearer {box.env['VERA']}").status == 200 and box.send("GET", "/metrics").status == 200
    for path in ("/api/runs", "/api/ui", "/api/openapi.json", "/api/events", "/api/sessions"):
        assert box.send("GET", path, auth=f"Bearer {SCRAPE}").status == 401
    assert box.send("POST", "/api/kill-all", {}, auth=f"Bearer {SCRAPE}").status == 401
    assert box.send("GET", "/metrics", Host="other.example.com").status == 421


@pytest.mark.parametrize("value, message", [("short", "32 characters"), (None, "not available"), ("same", "different token")])
def test_an_unsafe_token_stops_the_start(box: Box, value: str | None, message: str) -> None:  # noqa: F811
    text = "same-0123456789-0123456789-0123456789"
    box.env |= {"VERA": text} | ({} if value is None else {"SCRAPE": text if value == "same" else value})
    (box.config / "daemon.toml").write_text('metrics_token_ref = "env://SCRAPE"\n[users.vera]\ntoken_ref = "env://VERA"\nrole = "viewer"\n')
    process = box.popen()
    error = process.communicate(timeout=20)[1]
    assert process.returncode == 1 and message in error and text not in error


def test_the_text_format() -> None:
    counter, histogram = Counter("workflow"), Histogram("workflow")
    counter.add('a"b\\c\nd\ud800')
    for ms in (0, 100, 101, 1e12):
        histogram.add("x", ms=ms)
    text = render([Family("runs_total", "counter", "Runs", counter.samples()), Family("time_ms", "histogram", "Time", histogram.samples()), Family("idle", "gauge", "Idle", [Sample({}, 1.5)])])
    assert 'runs_total{workflow="a\\"b\\\\c\\nd?"} 1\n' in text and "\nidle 1.5\n" in text
    found = numbers(text)
    counts = [found["time_ms_bucket", frozenset({("workflow", "x"), ("le", limit)})] for limit in (*map(str, BUCKETS_MS), "+Inf")]
    assert counts == [2, 3, *[3] * (len(BUCKETS_MS) - 2), 4] and found["time_ms_count", frozenset({("workflow", "x")})] == 4


def test_connections_and_packs_without_a_secret(box: Box) -> None:  # noqa: F811
    (box.root / "workspace.toml").write_text("")  # the root that a pack can be below
    (box.root / "packs").mkdir()
    (box.root / "packs/desk.toml").write_text('[connections.desk]\nbase_url = "https://desk.example.com"\nmethods = ["GET"]\npaths = ["/*"]\nsecret_ref = "env://DESK_TOKEN"\n')
    for name in ("one", "two"):
        box.write(name, ECHO)
        (box.root / name / "config.toml").write_text(f'packs = ["../packs/desk.toml"]\n[workflow]\nname = "{name}"\n[connections.mine]\nuse = "desk"\n')
    box.env["DESK_TOKEN"] = "a-secret-value-of-the-desk"
    box.start()
    reply = box.send("GET", "/api/connections").data
    assert [(row["name"], row["pack"], row["secret_ref"], row["workflows"]) for row in reply["connections"]] == [
        (name, "../packs/desk.toml", "env://DESK_TOKEN", ["one/workflow.py", "two/workflow.py"]) for name in ("desk", "mine")], reply
    assert reply["packs"][0]["connections"] == ["desk"] and len(reply["packs"]) == 1 and "a-secret-value" not in str(reply)
