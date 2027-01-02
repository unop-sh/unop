import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, ToolSpec
from unop.manifest import digest
from unop_eject import Anomaly, Compiled, match, tokens
from unop_eject.learn import Example, answer, held_out, learn


class Triage(BaseModel):
    severity: str
    summary: str


SCHEMA = digest("schema", TypeAdapter(Triage).json_schema())


def example(number: int, host: str, used: int, severity: str, summary: str | None = None, **more: Any) -> Example:
    return Example(f"run-{number}", "triage", SCHEMA, (), ("Triage this alert.", f"{{'host': '{host}', 'used': {used}}}"), (),
                   {"severity": severity, "summary": summary or f"{host} is at {used} %"})._replace(**more)


HIGH = [example(n, f"db-{n}", 90 + n, "high") for n in range(1, 6)]
LOW = [example(10 + n, f"web-{n}", 40 + n, "low") for n in range(1, 6)]


def ask(rules: Any, host: str, used: int) -> Any:
    found = answer(rules, example(0, host, used, ""))
    return found and found[1]


def test_rules_cover_what_the_examples_show_and_no_more() -> None:
    rules = learn(HIGH + LOW)
    assert [rule["examples"] for rule in rules] == [5, 5]
    assert ask(rules, "new-host.example.com", 93) == {"severity": "high", "summary": "new-host.example.com is at 93 %"}
    assert ask(rules, "db-1", 42) == {"severity": "low", "summary": "db-1 is at 42 %"}
    assert ask(rules, "db-1", 70) is None and ask(rules, "db-1", 99) is None  # between and above the seen values
    assert answer(rules, example(0, "a", 93, "", texts=("Triage this alert!", "{'host': 'a', 'used': 93}"))) is None
    assert answer(rules, example(0, "a b", 93, "")) is None  # a different form
    assert answer(rules, example(0, "a", 93, "", tools=("note",))) is None


def test_a_name_that_can_decide_is_not_free() -> None:
    rules = learn([example(n, f"prod-{n}", 90 + n, "high", "x") for n in range(1, 6)] + [example(9, "dev-1", 93, "low", "x")])
    assert ask(rules, "prod-2", 92)["severity"] == "high" and ask(rules, "dev-1", 93)["severity"] == "low"
    assert ask(rules, "dev-2", 93) is None and ask(rules, "prod-9", 93) is None


def test_contradictions_go_to_the_model() -> None:
    rules = learn([example(1, "db-1", 95, "high", "x"), example(2, "db-1", 95, "low", "x")])
    assert ask(rules, "db-1", 95) is None


def test_words_that_do_not_matter() -> None:
    runs = [item._replace(output={"severity": "high", "summary": text}) for item, text in zip(HIGH, (
        "Disk of db-1 full", "db-2 has no space", "Clean db-3 now", "db-4: 94 used", "Disk db-5 is at 95 percent"))]
    assert len(learn(runs)) == 5
    [rule] = learn(runs, free=["summary"])
    assert ask([rule], "db-77", 92) == {"severity": "high", "summary": "Disk db-77 is at 92 percent"}


def test_held_out_test_counts_wrong_answers() -> None:
    assert held_out(HIGH + LOW) == (6, 0, 4)  # the smallest and the largest value of each behavior ask the model
    wrong = [example(n, f"h-{n}", 50, "high" if n == 3 else "low", "x") for n in range(1, 6)]
    same, different, asks = held_out(wrong)
    assert different == 1 and same + asks == 4


def test_tokens_keep_the_text() -> None:
    text = "a-b.c 10.5% -3 [x_1]\n é 2026-12-25T10:00:00Z v1.2.3"
    assert "".join(tokens(text)) == text and "10.5" in tokens(text) and "-3" in tokens(text)
    assert match(["use ", 1, " %"], "use 97 %", {"1": {"range": [90, 99]}}) == {"1": "97"}
    assert match(["use ", 1, " %"], "use x %", {"1": {"range": [90, 99]}}) is None and match([1], "x", {}) is None


READ, WRITE = ToolSpec("look", {}, "read", None), ToolSpec("clean", {}, "mutate", "undo")
CALLS = [example(n, f"db-{n}", 90 + n, "high", "done", tools=("look", "clean"), calls=(
    ("look", {"host": f"db-{n}"}, {"path": f"/v{n}", "ok": True}), ("clean", {"path": f"/v{n}"}, {"freed": n}))) for n in range(1, 6)]


class Tools:
    def __init__(self, look: Any) -> None:
        self.look, self.calls = look, []

    async def __call__(self, call: Any) -> Any:
        self.calls.append((call.tool, dict(call.args)))
        return self.look if call.tool == "look" else {"freed": 12345}


def request(used: int) -> AgentRequest:
    return AgentRequest("Triage this alert.", [f"{{'host': 'db-9', 'used': {used}}}"], Triage, [READ, WRITE], Compiled([]).spec(None))


def test_tool_calls_wait_for_the_approval_and_use_earlier_results() -> None:
    async def go(tools: Tools) -> Any:
        runner = Compiled(json.loads(json.dumps(learn(CALLS))))
        waiting = await runner.start(request(93), tools)
        if isinstance(waiting, AgentSuspended):
            assert [(call.tool, call.args) for call in waiting.pending] == [("clean", {"path": "/v77"})] and len(tools.calls) == 1
            return await runner.resume(request(93), waiting.continuation, {waiting.pending[0].id: True}, tools)
        return waiting

    tools = Tools({"path": "/v77", "ok": True})
    assert asyncio.run(go(tools)) == AgentDone({"severity": "high", "summary": "done"}, "compiled rules", {})
    assert tools.calls == [("look", {"host": "db-9"}), ("clean", {"path": "/v77"})]
    for strange in ({"path": "/v77", "ok": False}, {"error": "x"}):
        tools = Tools(strange)
        with pytest.raises(Anomaly, match="look gave a result"):
            asyncio.run(go(tools))
        assert [name for name, _ in tools.calls] == ["look"]  # no change after a strange result
    with pytest.raises(Anomaly, match="no rule covers this input"):
        asyncio.run(Compiled(learn(CALLS)).start(request(20), Tools({})))


WORKFLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "disk"
# runner = "counted"
# tools = ["note"]
# ///
from pathlib import Path
from pydantic import BaseModel
from unop import Workflow

class Triage(BaseModel):
    severity: str
    summary: str

wf = Workflow()

@wf.undo("drop")
async def drop(ctx, data): Path(data).unlink()

@wf.tool(undo="drop")
async def note(ctx, host: str) -> str:
    Path(f"note-{host}").touch()
    ctx.record_undo(f"note-{host}")
    return "ok"

@wf.step("triage")
async def triage(ctx) -> Triage:
    return await ctx.agent.run("Triage.", context=[f"host {ctx.vars['host']} used {ctx.vars['used']}"], output_type=Triage, tools=["note"])

if __name__ == "__main__":
    wf.cli()
'''
RUNNER = '''
import json
from pathlib import Path
from unop.contracts import AgentDone, AgentSuspended, RunnerCapabilities, RunnerSpec, ToolCall
class Counted:
    def spec(self, model): return RunnerSpec("counted", "1", "m", {}, RunnerCapabilities("strict", False, "native"))
    async def start(self, req, invoke):
        with open("model-calls", "a") as file: file.write("x")
        host = req.context[0].split()[1]
        return AgentSuspended(host.encode(), [ToolCall("1", "note", {"host": host})])
    async def resume(self, req, continuation, decisions, invoke):
        host = continuation.decode()
        await invoke(ToolCall("1", "note", {"host": host}))
        return AgentDone({"severity": "high", "summary": f"{host} is full"}, "m", {})
'''


def test_unop_eject_from_the_journal_to_a_run_without_a_model(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "work"
    plugin = home / ".config/unop/plugins/counted"
    plugin.mkdir(parents=True)
    work.mkdir()
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["runner:counted"]\nentrypoint = "counted_runner:Counted"\n')
    (plugin / "counted_runner.py").write_text(RUNNER)
    (home / ".config/unop/policy.toml").write_text('tools = ["note"]\n')
    (work / "disk.py").write_text(WORKFLOW)

    def unop(*args: str, code: int = 0) -> str:
        done = subprocess.run([sys.executable, "-m", "unop.cli", *args], cwd=work, env={"HOME": str(home), "PATH": os.environ["PATH"]},
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert done.returncode == code, done.stdout + done.stderr
        return done.stdout

    def run(file: str, host: str, used: int) -> Any:
        waiting = json.loads(unop("run", file, "--json", "--var", f"host={host}", "--var", f"used={used}", code=75))
        unop("approve", waiting["approvals"][0]["approval_id"])
        return json.loads(unop("resume", waiting["run_id"], "--json"))

    for number in range(1, 5):
        last = run("disk.py", f"db-{number}", 90 + number)
    text = unop("eject", last["run_id"])
    assert "1 rules from 4 agent calls of 4 runs" in text and "0 a different answer" in text and "unop check disk_compiled.py" in text
    assert '# name = "disk-compiled"' in (work / "disk_compiled.py").read_text()
    calls = (work / "model-calls").stat().st_size
    done = run("disk_compiled.py", "db-50", 92)
    assert done["output"] == {"severity": "high", "summary": "db-50 is full"} and (work / "note-db-50").exists()
    assert (work / "model-calls").stat().st_size == calls  # the approval stays, the model is gone
    assert '"MATCH"' in unop("replay", done["run_id"], "--mode", "verify", "--json")
    unop("rollback", done["run_id"])
    assert not (work / "note-db-50").exists()
    assert run("disk_compiled.py", "db-51", 20)["state"] == "SUCCEEDED"
    assert (work / "model-calls").stat().st_size == calls + 1  # not a known input: the model decides
    assert "exists" in subprocess.run([sys.executable, "-m", "unop_eject.cli", last["run_id"]], cwd=work, capture_output=True, text=True).stderr
