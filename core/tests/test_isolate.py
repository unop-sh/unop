"""The isolation protocol: V01_CONTRACT.md section 3.16. The executor of these tests starts a plain process, thus it isolates nothing.

plugins/unop-container has the tests of a real box.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from test_term_and_dry_run import Box, box  # noqa: F401
from unop.isolate import conform, safe

RULES = ('[connections.api]\nbase_url = "{url}"\nmethods = ["GET", "POST", "DELETE"]\npaths = ["/v1/*"]\nallow_private_network = true\n'
         'tools = []\n')
PLUGIN = '''
import os, sys
class Plain:
    def start(self, box):
        assert box.outputs.is_dir()
        return [sys.executable, *(["-c", os.environ["FAKE"]] if "FAKE" in os.environ else box.arguments)]
    def stop(self, box): return None
'''


@pytest.fixture
def plain(box: Box) -> Box:  # noqa: F811
    folder = box.home / ".config/unop/plugins/plain"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["executor:plain"]\nentrypoint = "plain_executor:Plain"\n')
    (folder / "plain_executor.py").write_text(PLUGIN)
    box.policy('executor = "plain"\ntools = ["note", "peek", "absent__tool"]\n' + RULES.replace("tools = []\n", ""))
    return box


def write(box: Box, body: str, extra: str = "") -> None:  # noqa: F811
    box.write(body, extra)
    path = box.work / "flow.py"
    path.write_text(path.read_text().replace('# secret_ref = "env://ABSENT_TOKEN"\n', "").replace("Workflow(runner=Live())", "Workflow()"))


def result(run: subprocess.CompletedProcess[str]) -> Any:
    assert run.stdout, run.stderr
    return json.loads(run.stdout)


FLOW = '''
@wf.step("make")
async def make(ctx) -> dict:
    ctx.output_path("note.txt").write_text(ctx.read("flow.py").decode()[:5])
    print("a print is not a message", ctx.now() > 0)
    answer = await ctx.request("api", "POST", "/v1/items", undo="remove", json={"a": 1})
    ctx.record_undo(answer.call_id, {"id": 1})
    return {"status": answer.status}
'''


@pytest.mark.parametrize("executor", ["", "plain"])
def test_run_resume_verify_and_rollback(plain: Box, executor: str) -> None:
    policy = plain.home / ".config/unop/policy.toml"
    policy.write_text(policy.read_text().replace('executor = "plain"', f'executor = "{executor}"' if executor else ""))
    write(plain, FLOW)
    run = plain.run("run", "flow.py", "--json")
    waiting = result(run)
    assert run.returncode == 75 and plain.seen == [] and ("[plain] a print is not a message True" in run.stderr) is bool(executor)
    assert plain.run("approve", waiting["approvals"][0]["approval_id"]).returncode == 0
    policy.write_text(policy.read_text().replace('executor = "plain"', ""))  # the run keeps its executor
    done = plain.run("resume", waiting["run_id"], "--json")
    assert result(done)["output"] == {"status": 200} and ("[plain]" in done.stderr) is bool(executor)
    assert (plain.work / "outputs" / waiting["run_id"] / "note.txt").exists()
    verify = plain.run("replay", waiting["run_id"], "--mode", "verify", "--json")
    assert result(verify)["result"] == "MATCH", verify.stdout
    assert ("[plain]" in verify.stderr) is bool(executor)
    assert result(plain.run("rollback", waiting["run_id"], "--json"))["state"] == "ROLLED_BACK"
    assert plain.seen == ["POST /v1/items", "DELETE /v1/items/1"]


def test_acceptance_for_isolated_runs_does_not_permit_a_run_with_user_rights(plain: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    from unop import policy

    monkeypatch.setenv("HOME", str(plain.home))
    one = policy.Acceptance(Path("/a/flow.py"), "m", "c", isolated=True)
    policy.accept(one)
    assert policy.is_accepted(one) and not policy.is_accepted(one._replace(isolated=False))
    two = policy.Acceptance(Path("/b/flow.py"), "m", "c")
    policy.accept(two)
    assert policy.is_accepted(two._replace(isolated=True))


def test_the_operator_can_isolate_each_run(plain: Box) -> None:
    write(plain, '@wf.step("a")\nasync def a(ctx):\n    print("here")\n    return 1')
    assert "[plain] here" in plain.run("run", "flow.py", "--json").stderr
    policy = plain.home / ".config/unop/policy.toml"
    policy.write_text(policy.read_text().replace('executor = "plain"\n', ""))
    assert "[plain] here" not in plain.run("run", "flow.py", "--json").stderr


def test_choice_of_the_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    from unop import isolate, policy
    from unop.runtime import RunError

    operator = [policy.Layer("operator", {"executor": "a"})]
    assert isolate.choose([], False, None) is None and isolate.choose([], False, "b") == "b"
    assert isolate.choose(operator, False, None) == "a" == isolate.choose(operator, False, "b")
    for installed, words in (({}, "no installed plugin"), ({"executor:a": 1, "executor:b": 1}, "to one of: a, b")):
        monkeypatch.setattr(isolate.plugins, "discover", lambda found=installed: found)
        with pytest.raises(RunError, match=words):
            isolate.choose([], True, None)
    monkeypatch.setattr(isolate.plugins, "discover", lambda: {"executor:a": 1, "runner:x": 1})
    assert isolate.choose([], True, None) == "a"
    with pytest.raises(RunError, match="different executors"):
        isolate.choose([*operator, policy.Layer("operator", {"executor": "b"})], False, None)


def test_the_author_cannot_select_the_executor_or_start_a_program_outside(plain: Box) -> None:
    step = '@wf.step("a")\nasync def a(ctx): return 1'
    write(plain, step, "[[tool.unop.hooks]]\n# on = \"step.before\"\n# command = \"touch hooked\"")
    run = plain.run("run", "flow.py", "--isolate")
    assert run.returncode == 1 and "outside the isolation" in run.stderr and not (plain.work / "hooked").exists()
    write(plain, step, '[tool.unop.plugins.plain]\n# program = "x"')
    run = plain.run("run", "flow.py", "--isolate")
    assert run.returncode == 1 and "An operator must write this table" in run.stderr
    from unop import schema

    assert "executor" in schema.Policy.model_fields and "executor" not in schema.Config.model_fields


@pytest.mark.parametrize("outputs", ["../out", ".", ".runtime/x", "/tmp"])
def test_the_outputs_directory_stays_below_the_workflow(plain: Box, outputs: str) -> None:
    write(plain, '@wf.step("a")\nasync def a(ctx): return 1')
    (plain.work / "config.toml").write_text(f'outputs = "{outputs}"\n[workflow]\nname = "x"\n')
    run = plain.run("run", "flow.py", "--isolate")
    assert run.returncode == 1 and "outputs directory" in run.stderr


@pytest.mark.parametrize(("code", "words"), [
    ("print('not json')", "stopped"),
    ("import sys; sys.exit(9)", "exit code 9"),
    ("import sys, json; m = json.loads(sys.stdin.readline()); print(json.dumps({'to': m['id'], 'value': {'steps': 5, 'tools': {}}}), flush=True); sys.stdin.read()", "steps"),
    ("import sys, json; m = json.loads(sys.stdin.readline()); print(json.dumps({'to': m['id'], 'error': {'message': 'a\\x1b[2Jb'}}), flush=True); sys.stdin.read()", "a\\x1b[2Jb"),
    ("print('x' * 17_000_000, flush=True); import time; time.sleep(9)", "stopped")])
def test_a_wrong_or_hostile_process_cannot_stop_the_kernel(plain: Box, code: str, words: str) -> None:
    write(plain, '@wf.step("a")\nasync def a(ctx): return 1')
    run = plain.run("run", "flow.py", "--isolate", FAKE=code)
    assert run.returncode == 1 and words in run.stderr and "Traceback" not in run.stderr and "\x1b" not in run.stderr, run.stderr


HOSTILE = '''
import json, sys
def read(): return json.loads(sys.stdin.readline())
def put(**m): print(json.dumps(m), flush=True)
m = read()
put(to=m["id"], value={"steps": [{"id": "a", "key": None, "scope": "run", "connections": None, "retries": 0, "backoff_s": 0.0}],
                       "tools": {}, "undos": [], "main": False, "runner": None})
m = read(); on = m["id"]; got = []
def ask(op, **data):
    put(id=len(got) + 1, on=on, op=op, **data); got.append(read())
ask("execute", argv=["touch", "x"]); ask("_answer"); ask("subflow", name="x", variables={})
ask("file", path="../../etc/passwd", digest="0"); ask("request", connection="api", method="POST", path="/other", undo=None, irreversible=True, args={})
ask("request", connection="api", method="GET", path="/v1/../x", undo=None, irreversible=False, args={}); ask("record_undo", call_id="call-1", data=1)
ask("agent", prompt="x", schema={}, options={"runner": 1})
put(id=99, on=[], op="now"); got.append(read()); put(id=100, on=12345, op="now"); got.append(read())
put(to=on, value=["error" in item for item in got]); sys.stdin.read()
'''


def test_the_process_gets_only_what_a_step_context_gives(plain: Box) -> None:
    write(plain, '@wf.step("a")\nasync def a(ctx): return 1')
    run = result(plain.run("run", "flow.py", "--isolate", "--json", FAKE=HOSTILE))
    assert plain.seen == [] and run["output"] == [True] * 10, run
    assert "/other is not permitted" in str(run["trace"])


def test_the_output_of_a_step_and_a_change_in_a_tool(plain: Box) -> None:
    write(plain, '''
@wf.step("one")
async def one(ctx): return {"n": 1}
@wf.step("two")
async def two(ctx): return ctx.output("one")["n"] + 1
''')
    assert result(plain.run("run", "flow.py", "--isolate", "--json"))["output"] == 2
    policy = plain.home / ".config/unop/policy.toml"
    policy.write_text(policy.read_text() + 'gates = { POST = "allow" }\n')
    write(plain, '''
from unop.contracts import ToolCall
from unop.defaults.mock_runner import MockAgentRunner
wf.runner = MockAgentRunner(calls=[ToolCall("c1", "absent__tool", {})], output="done")
box = {}
@wf.tool(risk="mutate", irreversible=True)
async def absent__tool(tool_ctx) -> str:
    return str((await box["ctx"].request("api", "POST", "/v1/items", irreversible=True, json={})).status)
@wf.step("ask")
async def ask(ctx):
    box["ctx"] = ctx
    return await ctx.agent.run("go", output_type=str, tools=["absent__tool"])
''')
    waiting = result(plain.run("run", "flow.py", "--isolate", "--json"))
    assert plain.run("approve", waiting["approvals"][0]["approval_id"]).returncode == 0
    run = plain.run("resume", waiting["run_id"], "--json")
    assert run.returncode == 1 and "cannot send a change of its own" in run.stdout + run.stderr and plain.seen == []


def test_a_process_that_ends_leaves_a_run_that_can_resume(plain: Box) -> None:
    write(plain, '@wf.step("a")\nasync def a(ctx):\n    import os\n    if not ctx.output_path("m").exists():\n        ctx.output_path("m").touch()\n        os._exit(3)\n    return 7')
    run = plain.run("run", "flow.py", "--isolate")
    assert run.returncode == 1 and "exit code 3" in run.stderr
    [row] = json.loads(plain.run("runs", "--json").stdout)
    assert row["state"] == "RUNNING" and result(plain.run("resume", row["run_id"], "--json"))["output"] == 7


def test_a_step_that_blocks_does_not_block_a_kill(plain: Box) -> None:
    write(plain, '@wf.step("a")\nasync def a(ctx):\n    import time\n    ctx.output_path("started").touch()\n    time.sleep(50)')
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "run", "flow.py", "--isolate", "--json"], cwd=plain.work, env=plain.env(),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    import time

    end = time.monotonic() + 20
    while not list(plain.work.glob("outputs/*/started")) and time.monotonic() < end:
        time.sleep(0.05)
    assert list(plain.work.glob("outputs/*/started"))
    [row] = json.loads(plain.run("runs", "--json").stdout)
    plain.run("kill", row["run_id"])
    out, _ = process.communicate(timeout=20)
    assert json.loads(out)["state"] == "FAILED"


def test_dry_run_with_fixtures(plain: Box) -> None:
    write(plain, FLOW)
    before = plain.files()
    run = result(plain.run("run", "flow.py", "--isolate", "--dry-run", "--json"))
    assert run["state"] == "SUCCEEDED" and plain.seen == [] and plain.files() - before <= {"__pycache__"}


def test_conform_and_safe() -> None:
    schema = {"$defs": {"P": {"enum": ["low", "high"]}}, "type": "object", "required": ["p"], "additionalProperties": False,
              "properties": {"p": {"$ref": "#/$defs/P"}, "n": {"type": "integer", "default": 3}, "o": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}
    assert conform({"p": "low", "o": None}, schema) == {"n": 3, "p": "low", "o": None}
    for wrong in ({}, {"p": "mid"}, {"p": "low", "n": True}, {"p": "low", "o": 5}, {"p": "low", "x": 1}, []):
        with pytest.raises(ValueError):
            conform(wrong, schema)
    assert safe("a\x1b\x9b\u202eé\n") == "a\\x1b\\x9b\\u202eé\n"
