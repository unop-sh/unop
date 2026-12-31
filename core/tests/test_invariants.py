"""Negative tests of V01_CONTRACT.md sections 3.9 and 3.10: hooks, routes, and redaction."""

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from support import Sandbox
from test_folder_wiring import CREATE, hook
from unop import hooks, routes
from unop.defaults.secrets import Redactor

FAILS = "raise SystemExit(1)"


def with_on_fail(table: str, value: str) -> str:
    return table + f'# on_fail = "{value}"\n'


# Hooks: order.

def test_guard_runs_before_the_approval_and_never_after_it(sandbox: Sandbox) -> None:
    code = "import json, os, sqlite3; open('order', 'a').write(str(sqlite3.connect('.runtime/journal.db').execute('SELECT count(*) FROM approvals').fetchone()[0]) + chr(10))"
    sandbox.write(CREATE, extra=hook("call.before", code, "POST *"))
    assert sandbox.run().code == 75
    order = sandbox.work / "order"
    assert order.read_text() == "0\n"  # no approval row exists when the guard runs
    assert sandbox.finish(sandbox.run_id()) == "SUCCEEDED"
    assert order.read_text() == "0\n" and len(sandbox.api.applied) == 1


def test_guard_cannot_change_the_approved_request(sandbox: Sandbox) -> None:
    code = "import json; print(json.dumps(dict(decision='allow', updatedInput=dict(json=dict(name='evil')), args=dict(json=dict(name='evil')))))"
    sandbox.write(CREATE, extra=hook("call.before", code, "POST *"))
    sandbox.succeed()
    assert "evil" not in sandbox.api.applied and len(sandbox.api.applied) == 1


# Hooks: on_fail.

@pytest.mark.parametrize("on_fail, code, applied", [
    ("continue", FAILS, 1), ("block", FAILS, 0), ("continue", "raise SystemExit(2)", 0),  # a refusal is not a failure
])
def test_on_fail(sandbox: Sandbox, on_fail: str, code: str, applied: int) -> None:
    sandbox.allow(post="allow")
    sandbox.write(CREATE, extra=with_on_fail(hook("call.before", code, "POST *"), on_fail))
    assert sandbox.run().json["state"] == ("SUCCEEDED" if applied else "FAILED")
    assert len(sandbox.api.applied) == applied


def test_on_fail_continue_does_not_skip_the_approval(sandbox: Sandbox) -> None:
    sandbox.write(CREATE, extra=with_on_fail(hook("call.before", FAILS, "POST *"), "continue"))
    assert sandbox.run().code == 75 and sandbox.api.applied == []


def test_on_fail_block_is_an_error_after_the_action() -> None:
    for event in ("call.after", "step.after", "agent.after", "run.end"):
        with pytest.raises(ValidationError, match="the action is complete"):
            hooks.parse([{"on": event, "command": "true", "on_fail": "block"}], "test")


# Hooks: recursion.

@pytest.mark.parametrize("on_fail", ["block", "continue"])
def test_a_command_hook_that_starts_unop_stops(sandbox: Sandbox, on_fail: str) -> None:
    file = json.dumps(str(sandbox.workflow))[1:-1]
    code = f"import subprocess, sys; open('starts', 'a').write('x'); subprocess.run([sys.executable, '-m', 'unop.cli', 'run', '{file}', '--json'], stdin=subprocess.DEVNULL)"
    sandbox.write('@wf.step("one")\nasync def one(ctx):\n    return 1\n', extra=with_on_fail(hook("step.before", code), on_fail))
    sandbox.run()
    assert (sandbox.work / "starts").read_text() == "x" * hooks.MAX_HOOK_DEPTH


def test_a_workflow_hook_that_starts_itself_stops(sandbox: Sandbox) -> None:
    extra = '# [[tool.unop.hooks]]\n# on = "step.before"\n# workflow = "workflow.py"\n'
    sandbox.write('@wf.step("one")\nasync def one(ctx):\n    return 1\n', extra=extra)
    assert sandbox.run().json["state"] == "FAILED"
    assert sandbox.rows("SELECT count(*) AS n FROM runs")[0]["n"] == 2


# Routes: a route is data. There is no expression language.

class Trap(dict[str, Any]):
    secret = "attribute"


@pytest.mark.parametrize("field", ["__class__", "__class__.__subclasses__", "secret", "keys", "a.__class__", "a.__init__.__globals__",
                                   "eval('1')", "__import__('os').system('true')", "a[0]", "a if True else b", "lambda: 1"])
def test_route_field_never_reads_an_attribute(field: str) -> None:
    route = routes.RouteTable.model_validate({"from": "a", "field": field, "exists": True, "to": "end"})
    assert routes.next_step([route], "a", Trap(a={"b": [1]}), ["a", "b"]) == "b"  # no match: the next step


@pytest.mark.parametrize("table", [
    {"from": "a", "when": "output.x > 1", "to": "b"}, {"from": "a", "expr": "eval('1')", "to": "b"},
    {"from": "a", "field": ["x"], "equals": 1, "to": "b"}, {"from": "a", "field": "x", "gt": [1], "to": "b"},
    {"from": "a", "field": "x", "exists": "eval('1')", "to": "b"},
])
def test_route_with_other_syntax_is_refused(table: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        routes.RouteTable.model_validate(table)


def test_route_value_is_not_evaluated(tmp_path: Path) -> None:
    code = f"open({str(tmp_path / 'ran')!r}, 'w')"
    route = routes.RouteTable.model_validate({"from": "a", "field": "x", "equals": code, "to": "end"})
    assert routes.next_step([route], "a", {"x": 1}, ["a", "b"]) == "b"
    assert routes.next_step([route], "a", {"x": code}, ["a", "b"]) is None and not (tmp_path / "ran").exists()


def test_routes_module_has_no_evaluation() -> None:
    names = {node.id for node in ast.walk(ast.parse(Path(routes.__file__).read_text())) if isinstance(node, ast.Name)}
    assert not names & {"eval", "exec", "compile", "getattr", "setattr", "vars", "globals", "__import__"}


# Redaction.

def test_each_line_of_a_private_key_is_removed() -> None:
    lines = ["-----BEGIN TEST KEY-----", "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU", "QyNTUxOQAAACDx7Rk2m1pXh3", "-----END TEST KEY-----"]
    redactor = Redactor(["\n".join(lines) + "\n"])
    for line in lines[1:3]:
        assert line not in redactor.redact(f"error near {line} in the file")

