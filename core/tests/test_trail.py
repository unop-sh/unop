"""The lines of run, resume, rollback, and logs on a terminal: they fit, they have one header for each step, and no event is absent."""

import contextlib
import json
import os
import re
import struct
import subprocess
import sys
import unicodedata

import pytest
from support import Sandbox
from unop import term

pty = pytest.importorskip("pty", exc_type=ImportError)
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
BODY = """
IDS = ["3b29cc1c93e51b107579f6027cba10b" + digit for digit in "0123456789"]

@wf.undo("take_back_the_record")
async def take_back(ctx, data):
    await ctx.request("api", "DELETE", f"/v1/a_table_with_a_long_name_as_in_a_real_system/{data['record']}")

@wf.step("make_records")
async def make(ctx):
    for record in IDS:
        reply = await ctx.request("api", "POST", "/v1/a_table_with_a_long_name_as_in_a_real_system", undo="take_back_the_record", json={"name": record})
        ctx.record_undo(reply.call_id, {"record": record})

@wf.step("look")
async def look(ctx):
    for record in IDS:
        await ctx.request("api", "GET", f"/v1/a_table_with_a_long_name_as_in_a_real_system/{record}")
"""


def columns(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def terminal(sandbox: Sandbox, width: int, *args: str, **env: str) -> str:
    """The output on a real pseudo-terminal of this width."""
    fcntl, termios = pytest.importorskip("fcntl"), pytest.importorskip("termios")
    parent, child = pty.openpty()
    fcntl.ioctl(child, termios.TIOCSWINSZ, struct.pack("HHHH", 40, width, 0, 0))
    base = {key: value for key, value in sandbox.env.items() if key not in ("COLUMNS", "NO_COLOR", "CLICOLOR_FORCE", "UNOP_TERM")}
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", *args], cwd=sandbox.work, env=base | {"TERM": "xterm-256color"} | env, stdin=subprocess.DEVNULL,
                               stdout=child, stderr=subprocess.DEVNULL)
    os.close(child)
    data = b""
    with contextlib.suppress(OSError):  # Linux: EIO at the end
        while part := os.read(parent, 65536):
            data += part
    os.close(parent)
    assert process.wait(timeout=60) == 0, data
    return data.decode().replace("\r\n", "\n")


@pytest.fixture
def done(sandbox: Sandbox) -> str:
    """A finished run with 20 calls. The operator policy permits them."""
    sandbox.write(BODY)
    sandbox.allow(post="allow")
    result = sandbox.run()
    assert result.code == 0, result
    return str(result.json["run_id"])


def test_each_event_of_a_rollback_is_one_line_that_fits(sandbox: Sandbox, done: str) -> None:
    text = terminal(sandbox, 80, "rollback", done)
    lines = ESCAPE.sub("", text).splitlines()
    assert "\x1b[" in text and max(map(columns, lines)) < 80
    assert sum("DELETE /v1/" in line for line in lines) == sum(" UNDONE " in line for line in lines) == 10  # no event is absent
    assert lines.count(f"undo:take_back_the_record  {sandbox.api.url}") == 1 and text.count(sandbox.api.url) == 1
    assert "\x1b[31mDELETE \x1b[0m" in text and "\x1b[33m  ↺ UNDONE" in text and "\x1b[2m3b29cc1c…" in text and text.count("\x1b[2mcall-") == 10


def test_logs_fit_and_have_each_event(sandbox: Sandbox, done: str) -> None:
    events = [json.loads(line) for line in sandbox.cli("logs", done, "--jsonl").out.splitlines()]
    for width in (40, 80, 200):
        lines = ESCAPE.sub("", terminal(sandbox, width, "logs", done)).splitlines()
        assert max(map(columns, lines)) < width
        rows = [line for line in lines if re.match(r" +\d+  \d\d:", line)]
        assert [int(line.split()[0]) for line in rows] == [event["seq"] for event in events]
        assert sum(sandbox.api.url in line for line in lines) == 1


def test_no_color_keeps_the_layout(sandbox: Sandbox, done: str) -> None:
    color, plain = terminal(sandbox, 80, "logs", done), terminal(sandbox, 80, "logs", done, NO_COLOR="1")
    assert "\x1b" not in plain and ESCAPE.sub("", color) == plain


def test_a_pipe_plain_and_verbose_have_the_complete_text(sandbox: Sandbox, done: str) -> None:
    pipe = sandbox.cli("logs", done).out
    address = f"{sandbox.api.url}/v1/a_table_with_a_long_name_as_in_a_real_system/3b29cc1c93e51b107579f6027cba10b9"
    assert address in pipe and "\x1b" not in pipe
    assert terminal(sandbox, 80, "logs", done, UNOP_TERM="plain") == terminal(sandbox, 80, "logs", done, "-v", NO_COLOR="1") == pipe
    assert sandbox.cli("logs", done, "--verbose").out == pipe
    verbose = ESCAPE.sub("", terminal(sandbox, 80, "rollback", done, "--verbose"))
    assert verbose.count(f"DELETE {address}\n") == 1 and "STATUS" in verbose


@pytest.mark.parametrize("command", ["run", "resume", "rollback", "logs"])
def test_the_flag_is_on_each_command(command: str) -> None:
    from unop.cli import build_parser
    assert build_parser().parse_args([command, "x", "-v"]).verbose is True and build_parser().parse_args([command, "x"]).verbose is False


def test_wide_characters_control_codes_and_long_reasons(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    monkeypatch.setenv("CLICOLOR_FORCE", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    trail = term.Trail()
    trail.show("報告" * 30, "BLOCKED", "DELETE https://api.example.com/v1/" + "項目" * 40 + ": not permitted by the operator")
    trail.show("two", "WARNING", "\x9b31m\u202e" + "x" * 50_000)
    trail.show("two", "LIVE", "")
    lines = ESCAPE.sub("", capsys.readouterr().out).splitlines()
    assert len(lines) == 5 and max(map(columns, lines)) <= 59
    assert "not permitted" in lines[1] and not {"\x9b", "\u202e"} & set("".join(lines))


def test_a_different_system_in_the_same_step_gets_a_new_header(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    trail = term.Trail()
    for host in ("a", "a", "b", "a"):
        trail.show("copy", "LIVE", f"GET https://{host}.example.com/v1/x")
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if not line.startswith(" ")] == [f"copy  https://{host}.example.com" for host in "aba"] and len(lines) == 7


@pytest.mark.parametrize("width", [40, 80, 95])
def test_a_folded_text_fits_and_loses_nothing(monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    monkeypatch.setenv("COLUMNS", str(width))
    monkeypatch.delenv("UNOP_TERM", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    text = "\n".join(["Approval needed:", "  step    change", f"  action  \"PATCH https://api.example.com/v1/records/{'ab12' * 8}\"",
                      "  args    " + json.dumps({"group": "Help Desk", "due": "2027-01-06", "note": "x" * 200, "wide": "\u754c" * 60}, ensure_ascii=False)])
    lines = term.fold(text).split("\n")
    assert max(map(columns, lines)) < width
    assert "".join("".join(lines).split()) == "".join(text.split())  # an approval shows the complete request
    assert sum(not line.startswith(" " * 10) for line in lines) == 4  # a new line cannot look like a new field
    monkeypatch.setenv("UNOP_TERM", "plain")
    assert term.fold(text) == text


def test_the_plan_and_the_result_fit(sandbox: Sandbox, done: str) -> None:
    for args in (["check", "workflow.py"], ["run", "workflow.py", "--dry-run"]):
        shown = re.sub(r"\x1b\[[0-9;]*m", "", terminal(sandbox, 60, *args))
        assert max(map(columns, shown.split("\n"))) < 60, shown
