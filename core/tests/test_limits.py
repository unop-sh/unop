"""Limits that an operator can set, the index of the events, and two plugins with one ID."""

import json
import sqlite3
import time
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest
from test_term_and_dry_run import Box, box  # noqa: F401
from unop import plugins, policy
from unop.journal import Journal
from unop.policy import Layer

RULES = ('tools = ["note", "peek", "absent__tool"]\n[connections.api]\nbase_url = "{url}"\nmethods = ["GET", "POST", "DELETE"]\n'
         'paths = ["/v1/*"]\nallow_private_network = true\n')


def write(box: Box, body: str, extra: str = "") -> None:
    box.write(body, extra)
    path = box.work / "flow.py"
    path.write_text(path.read_text().replace('# secret_ref = "env://ABSENT_TOKEN"\n', ""))


@pytest.mark.parametrize(("layers", "value"), [
    ([], 86400), ([("operator", 900_000)], 900_000), ([("operator", 50), ("operator", 70)], 50),
    ([("workflow", 900_000)], 86400), ([("workflow", 5), ("step", 9)], 5), ([("operator", 100), ("workspace", 200), ("step", 10)], 10)])
def test_an_author_can_only_lower_a_limit(layers: list[tuple[Any, int]], value: int) -> None:
    found = policy.limits([Layer(name, {"limits": {"approval_ttl_s": number}}) for name, number in layers])
    assert found == {"approval_ttl_s": value, "request_timeout_s": 30, "max_hook_depth": 2}


def test_acceptance_does_not_raise_a_limit_or_permit_http() -> None:
    layer = policy.accepted_layer([], {"limits": {"approval_ttl_s": 10**9}, "plugins": {"vault": {"allow_insecure_http": True, "x": 1}}})
    assert policy.limits([layer])["approval_ttl_s"] == 86400
    assert policy.plugin_table([layer], "vault") == {"x": 1}
    own = Layer("operator", {"plugins": {"vault": {"allow_insecure_http": True}}})
    assert policy.plugin_table([own, policy.accepted_layer([own], {"plugins": {"vault": {"x": 1}}})], "vault") == {"allow_insecure_http": True}


def test_acceptance_does_not_permit_a_private_network_or_a_connection_without_tls() -> None:
    table = {"allow_private_network": True, "tls": "off", "ca_file": "x"}
    layer = policy.accepted_layer([], {"plugins": {"vault": table, "postgres": table}})
    assert policy.plugin_table([layer], "vault") == policy.plugin_table([layer], "postgres") == {"ca_file": "x"}
    assert policy.plugin_table([Layer("operator", {"plugins": {"vault": table}}), layer], "events") == {}
    own = Layer("operator", {"plugins": {"vault": table}})
    assert policy.plugin_table([own, policy.accepted_layer([own], {"plugins": {"vault": {"ca_file": "y"}}})], "vault") == table


@pytest.mark.parametrize(("operator", "workflow", "seconds"), [("", "", 86400), ("7000", "", 7000), ("200000", "300000", 200000), ("7000", "60", 60)])
def test_life_of_an_approval(box: Box, operator: str, workflow: str, seconds: int) -> None:  # noqa: F811
    box.policy(RULES + (f"[limits]\napproval_ttl_s = {operator}\n" if operator else ""))
    write(box, '@wf.step("ask")\nasync def ask(ctx): await ctx.request("api", "POST", "/v1/items", irreversible=True)',
              f"[tool.unop.limits]\n# approval_ttl_s = {workflow}" if workflow else "")
    before = time.time()
    assert box.run("run", "flow.py", "--json").returncode == 75
    with sqlite3.connect(box.work / ".runtime/journal.db") as journal:
        [(expiry,)] = journal.execute("SELECT expires_at FROM approvals")
    assert -1 <= expiry - before - seconds < 30  # whole seconds


def test_time_limit_of_a_request(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    def slow(self: Any) -> None:
        time.sleep(4)

    monkeypatch.setattr(box.server.RequestHandlerClass, "do_GET", slow)
    box.policy(RULES + "[limits]\nrequest_timeout_s = 1\n")
    write(box, '@wf.step("read")\nasync def read(ctx): await ctx.request("api", "GET", "/v1/items")')
    run = box.run("run", "flow.py", "--json")
    assert run.returncode == 1 and json.loads(run.stdout)["state"] == "FAILED"
    assert "TimeoutError" in json.loads(run.stdout)["error"], run.stdout
    lines = [json.loads(line) for line in box.run("logs", json.loads(run.stdout)["run_id"], "--jsonl").stdout.splitlines()]
    assert lines[-1]["at"] - lines[0]["at"] < 3.5


def test_a_limit_must_be_more_than_zero(box: Box) -> None:  # noqa: F811
    box.write('@wf.step("a")\nasync def a(ctx): return 1', "[tool.unop.limits]\n# max_hook_depth = 0")
    result = box.run("check", "flow.py")
    assert result.returncode == 1 and "max_hook_depth" in result.stderr


def test_events_of_one_run_use_an_index(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    plan = journal.connection.execute("EXPLAIN QUERY PLAN SELECT * FROM events WHERE run_id = 'a' ORDER BY seq").fetchall()
    assert len(plan) == 1 and "USING INDEX events_by_run" in str(tuple(plan[0]))
    journal.close()


def test_two_plugins_with_one_id_stop_only_their_user(monkeypatch: pytest.MonkeyPatch) -> None:
    points = [EntryPoint(name, value, "unop.plugins") for name, value in
              (("secret:a", "json:loads"), ("secret:a", "json:dumps"), ("secret:b", "json:loads"), ("secret:b", "json:loads"))]
    monkeypatch.setattr(plugins, "entry_points", lambda group: points)
    monkeypatch.setattr(plugins, "_local", dict)
    assert {"secret:a", "secret:b"} <= plugins.discover().keys() and plugins.load("secret:b") is json.loads
    with pytest.raises(plugins.PluginError, match="two plugins provide secret:a: json:loads and json:dumps"):
        plugins.load("secret:a")
