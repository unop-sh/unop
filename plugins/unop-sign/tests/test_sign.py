import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from unop.journal import Journal
from unop_sign import Command, Ed25519, SignError, check_journal, sign, verify
from unop_sign.cli import new_key

WORKFLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "note"
# tools = ["note"]
# runner = "one"
# ///
from pathlib import Path
from unop import Workflow
wf = Workflow()

@wf.undo("drop")
async def drop(ctx, data): Path(data).unlink()

@wf.tool(undo="drop")
async def note(ctx, text: str) -> str:
    Path("note").write_text(text)
    ctx.record_undo("note")
    return "stored"

@wf.step("write")
async def write(ctx) -> str:
    return await ctx.agent.run("Write the note.", tools=["note"])

if __name__ == "__main__":
    wf.cli()
'''


RUNNER = '''
from unop.contracts import AgentDone, AgentSuspended, RunnerCapabilities, RunnerSpec, ToolCall
CALL = ToolCall("1", "note", {"text": "hello"})
class One:
    def spec(self, model): return RunnerSpec("one", "1", "m", {}, RunnerCapabilities("strict", False, "native"))
    async def start(self, req, invoke): return AgentSuspended(b"", [CALL])
    async def resume(self, req, continuation, decisions, invoke): return AgentDone(await invoke(CALL), "m", {})
'''


@pytest.fixture
def box(tmp_path: Path) -> Any:
    home, work = tmp_path / "home", tmp_path / "work"
    plugin = home / ".config/unop/plugins/one"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["runner:one"]\nentrypoint = "one_runner:One"\n')
    (plugin / "one_runner.py").write_text(RUNNER)
    work.mkdir()
    new_key(tmp_path / "key")
    (home / ".config/unop/policy.toml").write_text(
        f'tools = ["note"]\nevents = ["sign"]\n[plugins.sign]\nkey = "{tmp_path}/key"\npublic_key = "{tmp_path}/key.pub"\n')
    (work / "note.py").write_text(WORKFLOW)

    class Box:
        root, folder = tmp_path, work

        def run(self, *args: str, code: int = 0) -> str:
            done = subprocess.run([sys.executable, "-m", *args], cwd=work, env={"HOME": str(home), "PATH": os.environ["PATH"]},
                                  capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            assert done.returncode == code, done.stdout + done.stderr
            return done.stdout + done.stderr

        def finish(self) -> str:
            waiting = json.loads(self.run("unop.cli", "run", "note.py", "--json", code=75))
            self.run("unop.cli", "approve", waiting["approvals"][0]["approval_id"])
            self.run("unop.cli", "resume", waiting["run_id"], "--json")
            return str(waiting["run_id"])

    return Box()


def test_each_run_gets_a_receipt_that_shows_a_change(box: Any) -> None:
    run_id = box.finish()
    path = box.folder / ".runtime/receipts" / f"{run_id}.json"
    facts = json.loads(box.run("unop.cli", "sign", "--verify", str(path), "--journal"))
    assert facts["valid"] and facts["state"] == "SUCCEEDED" and facts["journal"] == "same" and facts["calls"] >= 1
    assert facts["approvals"][0]["decision"] == "GRANTED" and facts["approvals"][0]["actor"]
    receipt = json.loads(path.read_text())
    by = Ed25519(public_key=f"{box.root}/key.pub")

    def broken(change: Any, words: str) -> None:
        other = copy.deepcopy(receipt)
        change(other)
        with pytest.raises(SignError, match=words):
            verify(other, by)

    broken(lambda r: r["events"].pop(), "signature is wrong")
    broken(lambda r: r["events"].pop(3), "event 4")
    broken(lambda r: r["events"][2].update(at=1.0), "event 3")
    broken(lambda r: next(iter(r["requests"].values()))["args"].update(text="other"), "request in the receipt")
    broken(lambda r: r.update(run_id="other"), "event 1")
    broken(lambda r: r.pop("signature"), "not a correct receipt")
    new_key(box.root / "second")
    with pytest.raises(SignError, match="another key"):
        verify(receipt, Ed25519(public_key=f"{box.root}/second.pub"))
    with pytest.raises(SignError, match="public_key"):
        verify(receipt, Ed25519())

    box.run("unop.cli", "rollback", run_id)
    assert json.loads(box.run("unop_sign.cli", "--verify", str(path), "--journal"))["state"] == "ROLLED_BACK"
    path.write_text(json.dumps(receipt))
    assert "new events after the receipt" in box.run("unop_sign.cli", "--verify", str(path), "--journal")


@pytest.mark.parametrize(("statement", "words"), [
    ("UPDATE tool_calls SET request = replace(request, 'hello', 'other')", "request of call"),
    ("UPDATE tool_calls SET response = replace(response, 'stored', 'other')", "response of call"),
    ("UPDATE runs SET output = '\"other\"'", "output of the run"),
    ("UPDATE runs SET state = 'FAILED'", "row of the run"),
    ("UPDATE approvals SET actor = 'other'", "approval .* was changed"),
    ("DROP TRIGGER events_no_update; UPDATE events SET at = at + 1 WHERE seq = 4", "event 4"),
    ("DROP TRIGGER events_no_delete; DELETE FROM events WHERE seq = 4", "event 4"),
])
def test_a_change_in_the_journal_is_found(box: Any, statement: str, words: str) -> None:
    run_id = box.finish()
    database = sqlite3.connect(box.folder / ".runtime/journal.db")
    database.executescript(statement)
    database.close()
    journal = Journal(box.folder / ".runtime")
    try:
        with pytest.raises(SignError, match=words):
            check_journal(journal, run_id)
        with pytest.raises(SignError):
            sign(journal, run_id, Ed25519(f"{box.root}/key"))
    finally:
        journal.close()


def test_a_command_can_sign(tmp_path: Path) -> None:
    code = "import hashlib,sys; data=open(sys.argv[1],'rb').read(); print(hashlib.sha256(b'k'+data).hexdigest(), end='')"
    check = "import hashlib,sys; data=open(sys.argv[1],'rb').read(); sys.exit(open(sys.argv[2]).read() != hashlib.sha256(b'k'+data).hexdigest())"
    by = Command([sys.executable, "-c", code, "{message}"], [sys.executable, "-c", check, "{message}", "{signature}"])
    signature = by.sign(b"text")
    by.verify(b"text", signature)
    with pytest.raises(SignError, match="exited with 1"):
        by.verify(b"other", signature)
    with pytest.raises(SignError, match="sign_command"):
        Command().sign(b"text")


def test_the_private_key_must_be_private(tmp_path: Path) -> None:
    new_key(tmp_path / "key")
    (tmp_path / "key").chmod(0o644)
    with pytest.raises(SignError, match="chmod 600"):
        Ed25519(f"{tmp_path}/key").sign(b"x")
    with pytest.raises(FileExistsError):
        new_key(tmp_path / "key")
