import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from unop.contracts import FolderHook
from unop.hooks import Hook, Result, from_folder, matches, parse, run

EVENT: Any = {"event": "call.before", "workflow": "w", "run_id": "r1", "step": "s", "subject": "poke",
              "data": {"args": {"x": 1}, "call_id": "c1", "result": "done", "prompt": "hi", "output": "bye"}}


def unop(on: str = "call.before", **table: Any) -> Hook:
    return parse([{"on": on, **table}], "test")[0]


def go(hook: Hook, root: Path, ask: Any = None) -> Result:
    return asyncio.run(run(hook, EVENT | {"event": hook.on}, root=root, ask=ask))


@pytest.mark.parametrize("table", [
    {}, {"command": "x", "prompt": "y"}, {"command": ""}, {"command": []}, {"on": "never", "command": "x"},
    {"command": "x", "timeout_s": 0}, {"command": "x", "shell": True}])
def test_wrong_table(table: Any) -> None:
    with pytest.raises(ValidationError):
        parse([{"on": "call.before"} | table], "test")


def test_glob() -> None:
    hook = unop(match="POST *", command="x")
    assert matches(hook, "call.before", "POST https://a/b", None)
    assert not matches(hook, "call.before", "GET https://a/b", None)
    assert not matches(hook, "call.after", "POST https://a/b", None)


@pytest.mark.parametrize("script, denied", [
    ("exit 0", False), ("echo fine", False), ("echo '{\"decision\": \"allow\"}'", False),
    ("echo '{\"decision\": \"deny\", \"reason\": \"no\"}'", True), ("echo no >&2; exit 2", True),
    ("echo '{\"decision\": \"allow\"}'; exit 2", True), ("echo no >&2; exit 1", True), ("echo '{bad'", True),
    ("echo '{\"decision\": \"maybe\"}'", True)])
def test_command(tmp_path: Path, script: str, denied: bool) -> None:
    before, after = go(unop(command=script), tmp_path), go(unop("call.after", command=script), tmp_path)
    assert (before.decision == "deny") is denied and before.warning is None
    assert after.decision == "allow" and (after.warning is not None) is denied
    if "no" in script:
        assert "no" in before.reason


def test_hook_of_a_folder(tmp_path: Path) -> None:
    """The reader of the folder gives the pattern for the tool, the object for stdin, and the environment."""
    def hook(tools: str | None, command: Any = "cat > in.json; echo $PLACE > place") -> Hook:
        return from_folder([FolderHook("call.before", tools, command, 10, "test", lambda event, root: ({"seen": event["subject"]}, {"PLACE": "here"}))])[0]

    assert matches(hook(None), "call.before", "x", None) and not matches(hook(None), "call.after", "x", None)
    assert matches(hook("po"), "call.before", "x", "poke") and not matches(hook("po"), "call.before", "poke", None)
    with pytest.raises(ValueError):
        hook("(")
    assert go(hook(None), tmp_path) == Result("allow")
    assert json.loads((tmp_path / "in.json").read_text()) == {"seen": "poke"} and (tmp_path / "place").read_text() == "here\n"
    go(hook(None, ["/usr/bin/touch", "${PLACE}-${OTHER}"]), tmp_path)
    assert (tmp_path / "here-${OTHER}").exists()


@pytest.mark.parametrize("answer, denied", [
    ({"decision": "block", "reason": "no"}, True), ({"continue": False, "stopReason": "no"}, True), ({"decision": "approve"}, False),
    ({"output": {"innerDecision": "deny", "innerReason": "no"}}, True), ({"output": {"value": {"decision": "deny"}}}, False)])
def test_decision_words(tmp_path: Path, answer: Any, denied: bool) -> None:
    result = go(unop(command=["/bin/echo", json.dumps(answer)]), tmp_path)
    assert result == (Result("deny", "test: no") if denied else Result("allow"))


def test_list_has_no_shell_and_absent_program_refuses(tmp_path: Path) -> None:
    assert go(unop(command=["/bin/echo", "$(touch bad); touch bad"]), tmp_path).decision == "allow"
    assert not (tmp_path / "bad").exists()
    assert go(unop(command=["./absent"]), tmp_path).decision == "deny"


def test_event_is_on_stdin_and_cwd_is_root(tmp_path: Path) -> None:
    go(unop(command="cat > in.json; echo $UNOP_IN_HOOK > env"), tmp_path)
    assert json.loads((tmp_path / "in.json").read_text()) == EVENT
    assert (tmp_path / "env").read_text() == "1\n"


def test_timeout_kills_the_group(tmp_path: Path) -> None:
    started = time.monotonic()
    result = go(unop(command="(sleep 3; touch late) & sleep 30", timeout_s=1), tmp_path)
    assert result.decision == "deny" and "1 s" in result.reason and time.monotonic() - started < 3
    time.sleep(2.5)
    assert not (tmp_path / "late").exists()


def test_large_output_does_not_block(tmp_path: Path) -> None:
    result = go(unop(command="head -c 5000000 /dev/zero; head -c 5000000 /dev/zero >&2; exit 2"), tmp_path)
    assert result.decision == "deny" and len(result.reason) <= 2000


def test_prompt(tmp_path: Path) -> None:
    seen = []

    async def ask(text: str) -> tuple[bool, str]:
        seen.append(text)
        return "yes" in text.split("\n")[0], "because"

    async def broken(text: str) -> tuple[bool, str]:
        raise RuntimeError("model is down")

    async def slow(text: str) -> tuple[bool, str]:
        await asyncio.sleep(10)
        return True, ""

    assert go(unop(prompt="yes?"), tmp_path, ask) == Result("allow")
    assert go(unop(prompt="safe?"), tmp_path, ask) == Result("deny", "test: because")
    assert '"subject": "poke"' in seen[0]
    for other in (None, broken, slow):
        assert go(unop(prompt="yes?", timeout_s=1), tmp_path, other).decision == "deny"
    assert go(unop("call.after", prompt="yes?"), tmp_path).warning


GUARD = '''# /// script
# [tool.unop]
# name = "guard"
# ///
from unop import Workflow
wf = Workflow()
@wf.step("judge")
async def judge(ctx):
    if ctx.vars["event"]["subject"] == "crash":
        raise ValueError("crash")
    return {"decision": "deny" if ctx.vars["event"]["subject"] == "poke" else "allow", "reason": "guarded"}
'''


def test_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, root = tmp_path / "home", tmp_path / "work"
    (home / ".config/unop").mkdir(parents=True)
    root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (root / "guard.py").write_text(GUARD)
    hook = unop(workflow="guard.py")

    def subject(name: str) -> Result:
        return asyncio.run(run(hook, EVENT | {"subject": name}, root=root, ask=None))

    assert "exit code 77" in subject("peek").reason  # it needs its own acceptance
    from unop import policy
    from unop.manifest import load
    manifest = load(root / "guard.py")
    policy.accept(policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest))
    assert subject("peek") == Result("allow")
    assert subject("poke") == Result("deny", "test: guarded")
    assert "exit code 1" in subject("crash").reason
    monkeypatch.setenv("UNOP_IN_HOOK", "1")
    assert "cannot start a run" in subject("peek").reason
    assert go(unop("run.end", workflow="guard.py"), root).warning
    assert len(os.listdir(root / ".runtime/runs")) == 3
