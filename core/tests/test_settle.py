"""unop resume --settle: a person records what a call did that unop cannot repeat."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

DRIVER = '''from unop.contracts import Response


class Pager:
    idempotent = False

    def canonicalize(self, raw):
        return raw

    def classify(self, req):
        return "mutate"

    async def send(self, req, secret, external_key, timeout_s):
        with open("sent", "a") as file:
            file.write(req.target.rpartition("/")[2] + " ")
        return Response("", "unknown" if req.target.endswith("lost") else "applied", None, {"id": "1"})
'''
FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "pager"
# [tool.unop.connections.pager]
# type = "pager"
# base_url = "pager://desk"
# methods = ["CALL"]
# paths = ["*"]
# ///
from unop import Workflow

wf = Workflow()


@wf.undo("close")
async def close(ctx, data) -> None:
    await ctx.request("pager", "CALL", "close", irreversible=True)


@wf.step("open")
async def open_(ctx) -> None:
    await ctx.request("pager", "CALL", "open", undo="close")


@wf.step("page")
async def page(ctx) -> None:
    await ctx.request("pager", "CALL", "lost", irreversible=True)
'''


class Box:
    def __init__(self, root: Path) -> None:
        self.root = root
        plugin = root / "home/.config/unop/plugins/pager"
        plugin.mkdir(parents=True)
        (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["connection:pager"]\nentrypoint = "pager_driver:Pager"\n')
        (plugin / "pager_driver.py").write_text(DRIVER)
        (root / "home/.config/unop/policy.toml").write_text('[connections.pager]\ntype = "pager"\nbase_url = "pager://desk"\nmethods = ["CALL"]\npaths = ["*"]\ngates = { CALL = "allow" }\n')
        (root / "flow.py").write_text(FLOW)

    def unop(self, *words: str) -> tuple[int, str]:
        env = {"HOME": str(self.root / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
        done = subprocess.run([sys.executable, "-m", "unop.cli", *words], cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr

    def sent(self) -> list[str]:
        return (self.root / "sent").read_text().split()


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_the_cli_gives_the_command_and_the_run_can_end(box: Box) -> None:
    code, text = box.unop("run", "flow.py")
    run = re.search(r"unop resume (\S+)", text)[1]  # type: ignore[index]
    text = box.unop("resume", run)[1]
    assert code == 1 and "did the call have its effect" in text, text
    match = re.search(r"unop resume (\S+) --settle (\S+)=applied", text)
    assert match, text
    run, call = match.groups()
    assert f"--settle {call}=applied" in box.unop("resume", run)[1] and box.sent() == ["open", "lost"]  # never sent again
    assert "Calls with an unknown effect" in box.unop("resume", run, "--settle", "call-x=applied")[1]
    assert "applied or" in box.unop("resume", run, "--settle", f"{call}=yes")[1]
    code, text = box.unop("resume", run, "--settle", f"{call}=applied", "--as", "alice")
    assert "FAILED" in text and "NEEDS_OPERATOR" not in text and box.sent() == ["open", "lost"], text
    events = [json.loads(line) for line in box.unop("logs", run, "--jsonl")[1].splitlines()]
    assert [event["settled_by"] for event in events if "settled_by" in event] == [f"alice (uid:{os.getuid()})"]
    code, text = box.unop("rollback", run)
    assert code == 0 and "ROLLED_BACK" in text and box.sent() == ["open", "lost", "close"], text  # the other change can be undone now
    assert box.unop("verify-log")[0] == 0


def test_a_rollback_is_possible_after_failed(box: Box) -> None:
    run = re.search(r"unop resume (\S+)", box.unop("run", "flow.py")[1])[1]  # type: ignore[index]
    text = box.unop("resume", run)[1]
    run, call = re.search(r"unop resume (\S+) --settle (\S+)=applied", text).groups()  # type: ignore[union-attr]
    box.unop("resume", run, "--settle", f"{call}=failed")
    assert "ROLLED_BACK" in box.unop("rollback", run)[1] and box.sent() == ["open", "lost", "close"]
