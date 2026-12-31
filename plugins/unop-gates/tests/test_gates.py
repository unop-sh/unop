import asyncio
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import unop_gates
from unop import plugins, policy, system
from unop.contracts import Action, Request
from unop.defaults.approval import BALLOT, Ballot, Cast
from unop.manifest import load
from unop_gates import ComposeDriver

ACTION = Action("d1", "run-1", "step", Request("api", "POST", "https://x/y", {"n": 1}), None, int(time.time()) + 3600)


class Fake:
    """answer: True, False, None, an exception, or an async function."""

    def __init__(self, name: str, answer: Any, asked: list[str], receipt: str | None = None) -> None:
        self.name, self.answer, self.asked, self.text = name, answer, asked, receipt

    async def ask(self, action: Action) -> Any:
        self.asked.append(self.name)
        if isinstance(self.answer, Exception):
            raise self.answer
        return await self.answer() if callable(self.answer) else self.answer

    def receipt(self, digest: str) -> str | None:
        return self.text and f"{self.text} {digest}"


class Lab:
    def __init__(self, home: Path) -> None:
        self.home, self.asked, self.started = home, [], []  # type: tuple[Path, list[str], list[str]]
        self.drivers: dict[str, Any] = {name: Fake(name, answer, self.asked) for name, answer in {
            "yes": True, "yes2": True, "yes3": True, "no": False, "no2": False, "wait": None, "wait2": None}.items()}

    def load(self, name: str) -> Callable[..., Any]:
        if name == "approval:compose2":
            return ComposeDriver
        if name.removeprefix("approval:") not in self.drivers:
            raise plugins.PluginError(f"no installed plugin provides {name}")

        def make(**table: Any) -> Any:
            self.started.append(name)
            return self.drivers[name.removeprefix("approval:")]
        return make

    def add(self, name: str, answer: Any, receipt: str | None = None) -> None:
        self.drivers[name] = Fake(name, answer, self.asked, receipt)

    def ask(self, table: str, action: Action = ACTION) -> bool | None:
        self.asked.clear()
        self.gate = ComposeDriver(**tomllib.loads(table))
        return asyncio.run(self.gate.ask(action))


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lab:
    lab = Lab(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(unop_gates.IN_GATE, raising=False)
    monkeypatch.setattr(plugins, "load", lab.load)
    monkeypatch.setattr(plugins, "discover", lambda: {f"approval:{name}": None for name in lab.drivers})
    return lab


@pytest.mark.parametrize("table, answer, asked", [
    ('all = ["yes", "yes2"]', True, "yes yes2"),
    ('all = ["yes", "no", "yes2"]', False, "yes no"),
    ('all = ["wait", "no"]', None, "wait"),  # nobody is asked in vain
    ('any = ["yes", "no"]', True, "yes"),
    ('any = ["no", "wait", "yes"]', True, "no wait yes"),
    ('any = ["no", "no2"]', False, "no no2"),
    ('any = ["no", "wait"]', None, "no wait"),
    ('quorum = { required = 2, drivers = ["yes", "yes2", "no"] }', True, "yes yes2"),
    ('quorum = { required = 2, drivers = ["yes", "no", "yes2"] }', True, "yes no yes2"),
    ('quorum = { required = 2, drivers = ["no", "no2", "yes"] }', False, "no no2"),
    ('quorum = { required = 2, drivers = ["no", "wait", "yes"] }', None, "no wait"),
    ('quorum = { required = 2, drivers = ["yes", "wait", "no"] }', None, "yes wait no"),
    ('escalate = { primary = "yes", timeout_s = 5, fallback = "no" }', True, "yes"),
    ('escalate = { primary = "no", timeout_s = 5, fallback = "yes" }', False, "no"),
    ('escalate = { primary = "wait", timeout_s = 5, fallback = "yes" }', True, "wait yes"),
    ('escalate = { primary = "wait", timeout_s = 5, fallback = "wait2" }', None, "wait wait2"),
    ('any = [{ all = ["yes", "no"] }, { quorum = { required = 1, drivers = ["yes2"] } }]', True, "yes no yes2"),
    ('all = ["gate:people", "yes"]\n[gates.people]\nany = ["no", "yes2"]', True, "no yes2 yes"),
])
def test_table(lab: Lab, table: str, answer: bool | None, asked: str) -> None:
    assert lab.ask(table) is answer
    assert lab.asked == asked.split()
    assert (lab.gate.receipt("d1") is None) is (answer is None)


@pytest.mark.parametrize("table, problem", [
    ("", "exactly one"),
    ('all = ["yes"]\nany = ["yes"]', "exactly one"),
    ("all = []", "at least 1 item"),
    ('all = [""]', "at least 1 character"),
    ('all = ["yes", {}]', "exactly one"),
    ('all = ["yes"]\nal = 1', "al: Extra inputs"),
    ('all = [{ anny = ["yes"] }]', "anny: Extra inputs"),
    ('all = [{ any = ["yes"], gates = {} }]', "gates: Extra inputs"),
    ('all = ["absent"]', "no installed plugin provides approval:absent"),
    ('all = ["yes", "yes"]', "two times"),
    ('any = ["yes", "yes"]', "two times"),
    ('quorum = { required = 0, drivers = ["yes"] }', "greater than or equal to 1"),
    ('quorum = { required = true, drivers = ["yes"] }', "valid integer"),
    ('quorum = { required = 2, drivers = ["yes"] }', "there are 1 drivers"),
    ('quorum = { required = 1, drivers = [] }', "at least 1 item"),
    ('quorum = { required = 2, drivers = ["yes", "yes"] }', "two times"),
    ('quorum = { required = 2, drivers = ["yes", { any = ["no", "yes"] }] }', "yes can count two times"),
    ('escalate = { primary = "yes", timeout_s = true, fallback = "no" }', "valid integer"),
    ('escalate = { primary = "yes", timeout_s = 0, fallback = "no" }', "greater than 0"),
    ('escalate = { primary = "yes", fallback = "no" }', "timeout_s: Field required"),
    ('escalate = { primary = "terminal", timeout_s = 5, fallback = "yes" }', "terminal reads the terminal"),
    ('escalate = { primary = { any = ["yes", "terminal"] }, timeout_s = 5, fallback = "no" }', "terminal reads the terminal"),
    ('all = ["compose"]', "cannot contain compose"),
    ('all = ["compose2"]', "cannot contain compose"),
    ('all = ["gate:a"]', "no table gates.a"),
    ('all = ["yes"]\n[gates.a]\nall = ["yes"]', "no gate uses gates.a"),
    ('all = ["gate:yes"]\n[gates.yes]\nall = ["no"]', "Use a different name"),
    ('all = ["gate:terminal"]\n[gates.terminal]\nall = ["no"]', "Use a different name"),
    ('all = ["gate:a"]\n[gates.a]\nall = ["gate:a"]', "cycle: a -> a"),
    ('all = ["gate:a"]\n[gates.a]\nall = [{ any = ["gate:b"] }]\n[gates.b]\nall = ["gate:a"]', "cycle: a -> b -> a"),
    ('all = [{ all = [{ all = [{ all = [{ all = ["yes"] }] }] }] }]', "more than 4 gates"),
    ('max_gate_depth = 1\nall = [{ all = ["yes"] }]', "more than 1 gates"),
    ('max_gate_depth = true\nall = ["yes"]', "valid integer"),
    ('workflow = { path = "verify.py" }', "absolute path"),
    ('workflow = { path = "/no/such/file.py" }', "absolute path"),
])
def test_wrong_settings(lab: Lab, table: str, problem: str) -> None:
    with pytest.raises((ValueError, plugins.PluginError), match=problem) as caught:
        ComposeDriver(**tomllib.loads(table))
    assert "\n" not in str(caught.value) and not lab.asked


def test_a_server_that_asks_a_person_has_no_vote_in_a_gate(lab: Lab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """As unop-opa and unop-cedar if they have no decision: one person must not give two votes."""
    from unop.defaults import approval

    asked: list[str] = []

    def confirm(question: str) -> bool:
        asked.append(question)
        return True

    monkeypatch.setattr(approval, "confirm", confirm)
    lab.drivers["server"] = approval.CliApprovalDriver()
    assert lab.ask('all = ["terminal", "server"]') is None and len(asked) == 1
    assert lab.ask('any = ["server", "terminal"]') is True and len(asked) == 2 and "server" not in str(lab.gate.receipt("d1"))
    assert lab.ask('quorum = { required = 2, drivers = ["yes", "yes2", "server"] }') is True and len(asked) == 2
    assert "1 of 2 approvals" in capsys.readouterr().err


@pytest.fixture
def people(lab: Lab) -> Lab:
    for name, who in (("terminal2", "uid:1"), ("codeword", "uid:1"), ("key", "alice"), ("key2", "alice"), ("web", "alice (uid:1)"), ("web2", "bob (uid:1)")):
        lab.add(name, True)
        lab.drivers[name].principal = lambda digest, who=who: who if digest or who == "uid:1" else None  # a key names its person only after the signature
    return lab


@pytest.mark.parametrize("drivers, settings, answer", [
    ('"terminal2", "codeword"', "", None),  # one person at one computer
    ('"terminal2", "codeword"', "distinct_principals = false,", True),
    ('"key", "key2"', "", None),
    ('"terminal2", "key"', "", True),
    ('"web", "terminal2"', "", None),
    ('"web", "key"', "", None),
    ('"web", "web2"', "", True),
    ('"key", "key2", "web2"', "", True),
    ('{ any = ["terminal2"] }, { any = ["codeword"] }', "", None),  # also through gates
    ('{ any = ["terminal2"] }, { all = ["codeword", "key"] }', "", None),
    ('"yes", "yes2"', "", True),  # policy servers are different principals
])
def test_a_quorum_counts_persons(people: Lab, drivers: str, settings: str, answer: bool | None) -> None:
    assert people.ask(f"quorum = {{ {settings} required = 2, drivers = [{drivers}] }}") is answer


def test_a_refused_answer_is_not_stored(people: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    """The place stays free for a different person. The known person is not asked in vain."""
    stored: dict[str, Any] = {}
    token = BALLOT.set(Ballot({}, stored.__setitem__))
    try:
        assert people.ask('quorum = { required = 2, drivers = ["key", "key2"] }') is None and list(stored) == ["key"]
        assert "the answer of key2 does not count. alice already answered: key (alice)" in capsys.readouterr().err
        people.drivers["key2"].principal = lambda digest: "bob" if digest else None
        people.asked.clear()
        assert people.ask('quorum = { required = 2, drivers = ["key", "key2"] }') is True and people.asked == ["key2"]
    finally:
        BALLOT.reset(token)
    assert people.ask('quorum = { required = 2, drivers = ["terminal2", "codeword"] }') is None and "codeword" not in people.asked


def test_status_asks_nobody(people: Lab) -> None:
    gate = ComposeDriver(**tomllib.loads('quorum = { required = 2, drivers = ["terminal", "key"] }'))
    token = BALLOT.set(Ballot({"key": Cast(True, "alice", "key (alice)")}, lambda gate, vote: None))
    try:
        status = asyncio.run(gate.status(ACTION))
    finally:
        BALLOT.reset(token)
    assert status["open"] == ["terminal"] and status["result"] is None and not people.asked
    assert status["progress"] == ["quorum 2/2: 1 of 2 distinct principals approved: alice"]
    assert status["rule"] == "2 approvals from different persons or systems are necessary, from these 2: terminal; key"


def test_depth_limit_permits_four_gates(lab: Lab) -> None:
    assert lab.ask('all = [{ all = [{ all = [{ all = ["yes"] }] }] }]') is True


def test_a_child_starts_one_time_with_the_operator_settings(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    (lab.home / ".config/unop").mkdir(parents=True)
    (lab.home / ".config/unop/policy.toml").write_text('[plugins.yes]\nkey = "k"\n')
    seen: list[Any] = []
    monkeypatch.setattr(plugins, "load", lambda name: lambda **table: seen.append(table) or lab.drivers["yes"])
    assert lab.ask('any = [{ all = ["yes"] }, { any = ["yes"] }]') is True
    assert seen == [{"key": "k"}]


@pytest.mark.parametrize("table", ['all = ["bad", "yes"]', 'any = ["bad", "yes"]', 'quorum = { required = 1, drivers = ["bad", "yes"] }',
                                   'escalate = { primary = "bad", timeout_s = 5, fallback = "yes" }'])
@pytest.mark.parametrize("error", [RuntimeError("broken"), TimeoutError("own")])
def test_an_error_of_a_driver_stops_the_step(lab: Lab, table: str, error: Exception) -> None:
    lab.add("bad", error)
    with pytest.raises(type(error), match=str(error)):
        lab.ask(table)
    assert lab.asked == ["bad"] and lab.gate.receipt("d1") is None


def test_an_answer_that_is_not_a_boolean_never_grants(lab: Lab) -> None:
    lab.add("odd", "yes")
    assert lab.ask('any = ["odd"]') is False


def test_timeout_cancels_the_primary(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    ended: list[str] = []

    async def slow() -> bool:
        try:
            await asyncio.sleep(60)
        finally:
            ended.append("stopped before " + str(lab.asked))
        return True

    lab.add("slow", slow)
    assert lab.ask('escalate = { primary = "slow", timeout_s = 1, fallback = "no" }') is False
    assert ended == ["stopped before ['slow']"] and lab.asked == ["slow", "no"]
    assert "slow gave no answer in 1 s" in capsys.readouterr().err
    assert lab.gate.receipt("d1") == "escalate denied: fallback no"


def test_a_late_true_does_not_count(lab: Lab) -> None:
    async def ignores_the_cancel() -> bool:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            pass
        return True

    async def blocks_the_loop() -> bool:
        time.sleep(1.2)
        return True

    for late in (ignores_the_cancel, blocks_the_loop):
        lab.add("late", late)
        assert lab.ask('escalate = { primary = "late", timeout_s = 1, fallback = "wait" }') is None
        assert lab.ask('escalate = { primary = "late", timeout_s = 1, fallback = "no" }') is False


def test_a_cancel_from_outside_is_not_a_timeout(lab: Lab) -> None:
    async def slow() -> bool:
        await asyncio.sleep(60)
        return True

    async def stop() -> None:
        task = asyncio.create_task(gate.ask(ACTION))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    lab.add("slow", slow)
    gate = ComposeDriver(escalate={"primary": "slow", "timeout_s": 5, "fallback": "yes"})
    asyncio.run(stop())
    assert lab.asked == ["slow"]


@pytest.mark.parametrize("module", ["unop_codeword:CodewordDriver", "unop_opa:OpaDriver", "unop_cedar:CedarDriver"])
def test_a_plugin_that_reads_the_terminal_is_not_a_primary(lab: Lab, module: str) -> None:
    """Also under a different name, and as a subclass."""
    name, _, attribute = module.partition(":")
    kind = getattr(pytest.importorskip(name), attribute)
    lab.drivers["mine"] = object.__new__(type("Mine", (kind,), {}))
    with pytest.raises(ValueError, match="mine reads the terminal"):
        lab.ask('escalate = { primary = "mine", timeout_s = 5, fallback = "yes" }')
    ComposeDriver(escalate={"primary": "yes", "timeout_s": 5, "fallback": "mine"})


def test_terminal_is_the_driver_of_core(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("unop.defaults.approval.confirm", lambda question: "https://x/y" in question)
    assert lab.ask('all = ["terminal"]') is True
    lab.add("terminal", True)
    with pytest.raises(ValueError, match="Use a different name"):
        lab.ask('all = ["yes"]')


def test_an_expired_action_is_refused(lab: Lab) -> None:
    assert lab.ask('all = ["yes"]', ACTION._replace(expires_at=int(time.time()) - 1)) is False
    assert lab.asked == []

    async def slow() -> bool:
        await asyncio.sleep(2.1)
        return True

    lab.add("slow", slow)
    soon = ACTION._replace(expires_at=int(time.time()) + 2)
    assert lab.ask('any = ["slow", "yes"]', soon) is False and lab.asked == ["slow"]
    soon = ACTION._replace(expires_at=int(time.time()) + 2)
    lab.add("sleeps", lambda: asyncio.sleep(60))
    assert lab.ask('escalate = { primary = "sleeps", timeout_s = 3, fallback = "yes" }', soon) is False and lab.asked == ["sleeps"]


def test_receipt(lab: Lab) -> None:
    lab.add("opa", True)
    lab.add("fido2", True, "alice@example.com\nSHA256:abc")
    assert lab.ask('quorum = { required = 2, drivers = ["opa", "no", "fido2"] }') is True
    assert lab.gate.receipt("d1") == "quorum 2/3: opa, fido2 (alice@example.com SHA256:abc d1)"
    assert lab.gate.receipt("other") is None
    assert lab.ask('all = ["opa", { any = ["no", "fido2"] }]') is True
    assert lab.gate.receipt("d1") == "all: opa, [any: fido2 (alice@example.com SHA256:abc d1)]"
    assert lab.ask('quorum = { required = 2, drivers = ["no", "opa", "no2"] }') is False
    assert lab.gate.receipt("d1") == "quorum 2/3 denied: no, no2"


def test_a_wrong_receipt_does_not_change_the_decision(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.drivers["yes"].receipt = lambda digest: 1 / 0
    lab.drivers["yes2"].receipt = lambda digest: 7
    assert lab.ask('all = ["yes", "yes2"]') is True and lab.gate.receipt("d1") == "all: yes, yes2"
    assert "yes gave no receipt: ZeroDivisionError" in capsys.readouterr().err


def test_receipts_are_bounded_and_not_old(lab: Lab) -> None:
    for name in "abcd":
        lab.add(name, True, "x" * 500)
    assert lab.ask('all = ["a", "b", "c", "d"]') is True
    assert len(lab.gate.receipt("d1") or "") == 300
    for number in range(150):
        asyncio.run(lab.gate.ask(ACTION._replace(digest=f"n{number}")))
    assert len(lab.gate._evidence) == 100 and lab.gate.receipt("d1") is None and lab.gate.receipt("n149")
    lab.drivers["a"].answer = None
    assert asyncio.run(lab.gate.ask(ACTION._replace(digest="n149"))) is None
    assert lab.gate.receipt("n149") is None


VERIFIER = '''# /// script
# [tool.unop]
# name = "verify"
# ///
import asyncio
import contextlib
from unop import Workflow
from unop_gates import ApprovalVerdict
wf = Workflow()
@wf.step("judge")
async def judge(ctx) -> ApprovalVerdict:
    action = ctx.vars["action"]
    return ApprovalVerdict(approved=action["request"]["args"]["n"] == 1, reason="n is " + str(action["request"]["args"]["n"]))
'''


def accept(path: Path) -> None:
    manifest = load(path)
    policy.accept(policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest))


def with_args(**args: Any) -> Action:
    return ACTION._replace(request=ACTION.request._replace(args=args))


@pytest.fixture
def verifier(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(path for path in sys.path if path))
    path = lab.home / "verify.py"
    path.write_text(VERIFIER)
    return path


WORKFLOW = 'workflow = { path = "~/verify.py", timeout_s = 60 }'


def test_the_no_of_a_system_is_asked_again(lab: Lab, verifier: Path) -> None:
    """A ticket can get its approval after the first question. The no of a person is stored."""
    votes: dict[str, Cast] = {}
    token = BALLOT.set(Ballot(votes, votes.__setitem__))
    try:
        accept(verifier)
        assert lab.ask(WORKFLOW, with_args(n=2)) is False and votes == {}
        assert lab.ask(WORKFLOW, with_args(n=1)) is True and [vote.granted for vote in votes.values()] == [True]
    finally:
        BALLOT.reset(token)


def test_verifier_workflow(lab: Lab, verifier: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert lab.ask(WORKFLOW, with_args(n=1)) is None
    shown = capsys.readouterr().err
    assert "not accepted" in shown and f"check {verifier.resolve()} --accept" in shown
    accept(verifier)
    assert lab.ask(WORKFLOW, with_args(n=1)) is True
    receipt = lab.gate.receipt("d1") or ""
    assert receipt.startswith("workflow verify.py (") and receipt.endswith('"n is 1")')
    assert lab.ask(WORKFLOW, with_args(n=2)) is False
    assert lab.ask(WORKFLOW, with_args()) is None  # KeyError in the verifier
    assert "exit code 1" in capsys.readouterr().err
    verifier.write_text(VERIFIER.replace("== 1", "!= 0"))  # a changed version needs a new acceptance
    assert lab.ask(WORKFLOW, with_args(n=2)) is None


@pytest.mark.parametrize("output", ['{"approved": 1, "reason": "x"}', '{"approved": "true", "reason": "x"}', '{"approved": True}', "True",
                                    '{"approved": True, "reason": "x", "more": 1}', '{"approved": True, "reason": "x" * 501}', "None"])
def test_a_wrong_output_is_no_answer(lab: Lab, verifier: Path, output: str, capsys: pytest.CaptureFixture[str]) -> None:
    verifier.write_text(VERIFIER.replace(" -> ApprovalVerdict", "").split("    action =")[0] + f"    return {output}\n")
    accept(verifier)
    assert lab.ask(WORKFLOW) is None
    assert "the output is not ApprovalVerdict" in capsys.readouterr().err


def test_a_verifier_has_a_time_limit(lab: Lab, verifier: Path, capsys: pytest.CaptureFixture[str]) -> None:
    verifier.write_text(VERIFIER.replace("    action =", "    await asyncio.sleep(60)\n    action ="))
    accept(verifier)
    start = time.monotonic()
    assert lab.ask(WORKFLOW.replace("60", "3")) is None
    assert time.monotonic() - start < 30 and "no result in 3 s" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["1", "0", "-5", "x"])
def test_an_inherited_variable_only_stops_verifiers(lab: Lab, verifier: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    accept(verifier)
    monkeypatch.setenv(unop_gates.IN_GATE, value)
    assert lab.ask(WORKFLOW, with_args(n=1)) is None


# Real command-line runs with an operator policy in a private HOME.

SHIP = '''# /// script
# [tool.unop]
# name = "ship"
# tools = ["ship"]
# ///
from pathlib import Path
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall
class Model:
    def spec(self, model): return RunnerSpec("m", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke): return AgentDone(await invoke(ToolCall("1", "ship", {"n": 1})), "m", {})
wf = Workflow(runner=Model())
@wf.tool(irreversible=True)
async def ship(tool, n: int):
    with open(Path.home() / "shipped", "a") as file: file.write("x")
    return "shipped"
@wf.step("go")
async def go(ctx): return await ctx.agent.run("go", output_type=str, tools=["ship"])
'''
FAKES = '''from pathlib import Path
class Fake:
    def __init__(self, *, answer="wait"): self.answer = answer
    async def ask(self, action):
        with open(Path.home() / "asked", "a") as file: file.write(self.answer + " ")
        return {"yes": True, "no": False, "wait": None}[self.answer]
class Other(Fake): pass
class Me(Fake):
    def principal(self, digest):
        from unop import system
        return system.user()
'''


class Box:
    def __init__(self, home: Path) -> None:
        self.home, self.work, self.config = home, home / "work", home / ".config/unop"
        self.work.mkdir()
        (self.work / "ship.py").write_text(SHIP)
        for name, provides, entry in (("gates", "compose", "unop_gates:ComposeDriver"), ("one", "one", "fakes:Fake"), ("two", "two", "fakes:Other"), ("me", "me", "fakes:Me")):
            folder = self.config / "plugins" / name
            folder.mkdir(parents=True)
            (folder / "plugin.toml").write_text(f'[plugin]\nprovides = ["approval:{provides}"]\nentrypoint = "{entry}"\n')
            (folder / "fakes.py").write_text(FAKES)

    def approve(self, *args: str) -> tuple[int, str]:
        return self.text("approve", *args)

    def text(self, *args: str) -> tuple[int, str]:
        """Without --json. The policy stays as run() wrote it."""
        done = subprocess.run([sys.executable, "-m", "unop.cli", *args], cwd=self.work, stdin=subprocess.DEVNULL, env=self.env(),
                              capture_output=True, text=True, timeout=120)
        return done.returncode, done.stdout + done.stderr

    def env(self) -> dict[str, str]:
        return {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home), "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}

    def run(self, table: str, *command: str) -> tuple[int, dict[str, Any], str]:
        (self.config / "policy.toml").write_text(f'approval = "compose"\ntools = ["ship"]\n{table}\n')
        done = subprocess.run([sys.executable, "-m", "unop.cli", *(command or ("run", "ship.py")), "--json"], cwd=self.work, stdin=subprocess.DEVNULL,
                              env=self.env(), capture_output=True, text=True, timeout=120)
        return done.returncode, json.loads(done.stdout) if done.stdout else {}, done.stderr

    def shipped(self) -> int:
        return len((self.home / "shipped").read_text()) if (self.home / "shipped").exists() else 0


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(unop_gates.IN_GATE, raising=False)
    return Box(tmp_path)


def test_cli_a_restart_does_not_ask_a_driver_again(box: Box) -> None:
    table = '[plugins.compose]\nall = ["one", "two"]\n[plugins.one]\nanswer = "yes"\n[plugins.two]\nanswer = "%s"'
    code, result, _ = box.run(table % "wait")
    assert (code, result["state"], box.shipped()) == (75, "WAITING_APPROVAL", 0)
    code, result, _ = box.run(table % "yes", "resume", result["run_id"])
    assert (code, result["state"], result["output"], box.shipped()) == (0, "SUCCEEDED", "shipped", 1)
    assert (box.home / "asked").read_text() == "yes wait yes "
    code, result, _ = box.run(table % "no")
    assert (code, result["state"], box.shipped()) == (1, "FAILED", 1)


def test_cli_the_same_person_does_not_count_two_times(box: Box) -> None:
    me = system.user()
    table = '[plugins.compose]\nquorum = { required = 2, drivers = ["terminal", "me", "one"] }\n[plugins.me]\nanswer = "yes"\n[plugins.one]\nanswer = "%s"'
    code, result, shown = box.run(table % "wait")
    assert code == 75 and f"1 of 2 distinct principals approved: {me}" in shown
    approval = result["approvals"][0]["approval_id"]
    code, shown = box.approve(approval)  # terminal is open, but this person answered in the gate me
    assert code == 1 and f"{me} already answered: me ({me})" in shown
    code, result, shown = box.run(table % "yes", "resume", result["run_id"])
    assert code == 0 and "2 of 2" not in shown and (box.home / "asked").read_text() == "yes wait yes " and box.shipped() == 1


def test_cli_approve_answers_the_gate_terminal(box: Box) -> None:
    table = '[plugins.compose]\nall = ["terminal", "one", "two"]\n[plugins.one]\nanswer = "yes"\n[plugins.two]\nanswer = "yes"'
    _, result, _ = box.run(table)
    approval = result["approvals"][0]["approval_id"]
    code, shown = box.approve(approval)
    assert code == 0 and f"recorded: approved by {system.user()}" in shown and f"all: 1 of 3 approvals" in shown and "granted" not in shown
    code, shown = box.approve(approval)
    assert code == 1 and "terminal is not an open gate of this approval. Open gates: one, two" in shown
    code, shown = box.approve(approval, "--gate", "one", "--deny")
    assert code == 1 and "only one itself can deny" in shown
    assert "2 of 3 approvals" in box.approve(approval, "--gate", "one")[1]
    code, shown = box.approve(approval, "--gate", "two")
    assert code == 0 and "granted" in shown
    assert box.run(table, "resume", result["run_id"])[0] == 0 and (box.home / "asked").read_text() == "yes yes " and box.shipped() == 1


def test_cli_the_next_command_names_approve_only_for_an_open_terminal(box: Box) -> None:
    table = '[plugins.compose]\nall = ["terminal", "two"]'
    box.run(table)
    shown = box.text("run", "ship.py")[1]
    approve, resume = re.search(r"unop approve (ap-\S+) && unop resume (\S+)", shown).groups()  # type: ignore[union-attr]
    assert box.approve(approve)[0] == 0
    code, shown = box.text("resume", resume)
    assert code == 75 and "unop approve" not in shown


def test_cli_deny_without_a_gate_stops_the_action(box: Box) -> None:
    table = '[plugins.compose]\nquorum = { required = 2, drivers = ["terminal", "one", "two"] }'
    _, result, _ = box.run(table)
    approval = result["approvals"][0]["approval_id"]
    assert "recorded: denied" in box.approve(approval, "--gate", "terminal", "--deny")[1]  # one vote of three
    assert box.approve(approval, "--deny")[1].strip() == "denied" and "has a decision" in box.approve(approval)[1]
    assert box.run(table, "resume", result["run_id"])[1]["state"] == "FAILED" and box.shipped() == 0


@pytest.mark.parametrize("trust", [True, False])
def test_cli_a_name_is_a_person_only_if_the_operator_says_so(box: Box, trust: bool) -> None:
    table = f'[plugins.compose]\ntrust_as = {str(trust).lower()}\nquorum = {{ required = 2, drivers = ["terminal", "terminal"] }}'
    _, result, _ = box.run(table)
    approval = result["approvals"][0]["approval_id"]
    assert "1 of 2 distinct principals approved: " + ("alice" if trust else system.user()) in box.approve(approval, "--as", "alice")[1]
    for again in (["--as", "alice"], []):  # also not as the system user below that name
        code, shown = box.approve(approval, *again)
        assert code == 1 and "already answered" in shown
    code, shown = box.approve(approval, "--as", "bob")
    assert (code, "granted" in shown) == ((0, True) if trust else (1, False))
    assert box.run(table, "resume", result["run_id"])[0] == (0 if trust else 75) and box.shipped() == trust


def test_two_persons_at_the_same_moment_both_count(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    """bob answers after the program of alice read the votes. Her vote goes to the next open gate, and is not lost."""
    from unop import ballot, storage

    table = '[plugins.compose]\ntrust_as = true\nquorum = { required = 2, drivers = ["terminal", "terminal"] }'
    _, result, _ = box.run(table)
    approval, read, answers = result["approvals"][0]["approval_id"], ballot.driver_of_gates, []

    def late(journal: Any, approval_id: str) -> Any:
        found = read(journal, approval_id)
        if not answers:
            answers.append(box.approve(approval, "--as", "bob"))
        return found

    monkeypatch.setattr(ballot, "driver_of_gates", late)
    monkeypatch.chdir(box.work)
    journal = storage.journal(Path(".runtime"))
    try:
        assert ballot.decide(journal, approval, True, principal="server", actor="alice") is True
        assert {vote["principal"] for vote in journal.votes(result["run_id"], approval)} == {"alice", f"bob ({system.user()})"}
    finally:
        journal.close()
    assert answers[0][0] == 0 and box.run(table, "resume", result["run_id"])[0] == 0 and box.shipped() == 1


def test_one_person_in_two_gates_at_the_same_moment_does_not_block_the_second_gate(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second answer came after this program read the votes. In the journal, it would close its gate, and count for nobody."""
    from unop import ballot, storage

    me, table = system.user(), '[plugins.compose]\nquorum = { required = 2, drivers = ["terminal", "me"] }\n[plugins.me]\nanswer = "%s"'
    _, result, _ = box.run(table % "wait")
    (box.config / "policy.toml").write_text(f'approval = "compose"\ntools = ["ship"]\n{table % "yes"}\n')
    approval, read, answers = result["approvals"][0]["approval_id"], ballot.driver_of_gates, []

    def late(journal: Any, approval_id: str) -> Any:
        found = read(journal, approval_id)
        if not answers:
            answers.append(box.approve(approval, "--gate", "me"))
        return found

    monkeypatch.setattr(ballot, "driver_of_gates", late)
    monkeypatch.chdir(box.work)
    journal = storage.journal(Path(".runtime"))
    try:
        with pytest.raises(ballot.DecisionError, match="already answered"):
            ballot.decide(journal, approval, True, principal=me, actor=me)
        assert answers[0][0] == 0 and [vote["gate"] for vote in journal.votes(result["run_id"], approval)] == ["me"]
        assert ballot.decide(journal, approval, True, principal="bob", actor="bob") is True  # the gate terminal is still open
    finally:
        journal.close()
    assert box.run(table % "yes", "resume", result["run_id"])[0] == 0 and box.shipped() == 1


def test_only_a_newer_vote_of_the_same_person_refuses_a_vote(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    from unop import ballot, storage

    _, result, _ = box.run('[plugins.compose]\nall = ["terminal", "one", "two"]')
    run_id, approval = result["run_id"], result["approvals"][0]["approval_id"]
    monkeypatch.chdir(box.work)
    journal = storage.journal(Path(".runtime"))
    try:
        first, second, third = (ballot.open_ballot(journal, run_id, approval, lambda value: value) for _ in range(3))
        first.cast("terminal", Cast(True, "alice (uid:1)", ""))
        second.cast("one", Cast(True, "alice", ""))
        third.cast("one", Cast(True, "bob", ""))  # the word or the key of bob is not spent for nothing
        third.cast("two", Cast(True, "bob", ""))  # one ballot knows its own votes
        assert [first.lost, second.lost, third.lost] == [False, True, False]
        assert [vote["gate"] for vote in journal.votes(run_id, approval)] == ["terminal", "one", "two"]
    finally:
        journal.close()


def test_a_run_decides_with_the_votes_of_the_journal(box: Box) -> None:
    """A person answers the gate while its driver works. The journal has the first answer, thus the run uses it."""
    folder = box.config / "plugins/racer"
    folder.mkdir()
    (folder / "plugin.toml").write_text('[plugin]\nprovides = ["approval:racer"]\nentrypoint = "racer:Racer"\n')
    (folder / "racer.py").write_text('''import os, sqlite3, subprocess, sys
class Racer:
    def principal(self, digest): return "carol"
    async def ask(self, action):
        if "SECOND" in os.environ: return True
        [approval] = sqlite3.connect(".runtime/journal.db").execute("SELECT approval_id FROM approvals").fetchone()
        subprocess.run([sys.executable, "-m", "unop.cli", "approve", approval, "--gate", "racer"], check=True, capture_output=True, stdin=subprocess.DEVNULL, env=os.environ | {"SECOND": "1"})
        return False
''')
    code, result, shown = box.run('[plugins.compose]\nall = ["racer"]')
    assert (code, result["state"], box.shipped()) == (0, "SUCCEEDED", 1), shown


def test_cli_a_changed_vote_stops_the_resume(box: Box) -> None:
    table = '[plugins.compose]\nquorum = { required = 2, drivers = ["one", "two", "terminal"] }\n[plugins.one]\nanswer = "%s"\n[plugins.two]\nanswer = "wait"'
    _, result, _ = box.run(table % "yes")
    with contextlib.closing(sqlite3.connect(next((box.work / ".runtime").glob("*.db")))) as connection:
        connection.execute("DROP TRIGGER events_no_update")
        done = connection.execute("UPDATE events SET payload = replace(payload, '\"granted\": true', '\"granted\": false') WHERE type = 'approval.vote'")
        connection.commit()
    assert done.rowcount == 1
    code, result, shown = box.run(table % "yes", "resume", result["run_id"])
    assert code == 1 and "(approval.vote) was changed" in f"{result} {shown}" and box.shipped() == 0


def test_cli_run_refuses_wrong_settings(box: Box) -> None:
    code, _, shown = box.run('[plugins.compose]\nquorum = { required = 3, drivers = ["one", "two"] }')
    assert code == 1 and "required = 3, but there are 2 drivers" in shown and box.shipped() == 0


def test_cli_run_with_a_verifier_that_needs_an_approval(box: Box) -> None:
    """The gate of the verifier is the same gate. It does not start the verifier again, and nothing is shipped."""
    path = box.home / "verify.py"
    path.write_text(SHIP.replace("def ship(tool, n: int):", 'def ship(tool, n: int):\n    Path.home().joinpath("again").touch()'))
    table = '[plugins.compose]\nworkflow = { path = "~/verify.py", timeout_s = 60 }'
    code, result, shown = box.run(table)
    assert (code, result["state"], box.shipped()) == (75, "WAITING_APPROVAL", 0) and "waits for an approval" in shown
    assert not (box.home / "again").exists() and len(list((box.home / ".runtime/runs").iterdir())) == 1


@pytest.mark.parametrize("limit, state", [("== 1", "SUCCEEDED"), ("== 2", "FAILED")])
def test_cli_run_with_an_accepted_verifier(box: Box, limit: str, state: str) -> None:
    path = box.home / "verify.py"
    path.write_text(VERIFIER.replace("== 1", limit))
    accept(path)
    _, result, shown = box.run('[plugins.compose]\nworkflow = { path = "~/verify.py" }')
    assert result["state"] == state and "n is 1" in shown and box.shipped() == (state == "SUCCEEDED")
