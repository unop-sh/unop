"""Frames, keys, and the real program in a pseudo-terminal."""

import base64
import fcntl
import os
import pty
import random
import re
import select
import signal
import sqlite3
import struct
import subprocess
import sys
import termios
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_tui.cli import App, Signals, progress, terminal
from unop_tui.protocols import TERMINALS
from unop_tui.screen import EFFECTS, State, cells, fit, frame, line, move, plain

RUN = "20261226-000000-aaaaaaaa"
OTHER = "20261226-000000-bbbbbbbb"


def run(run_id: str = RUN, state: str = "WAITING_APPROVAL", waits: int = 1, name: str = "deploy") -> dict[str, Any]:
    return {"run_id": run_id, "workflow_id": name, "state": state, "created_at": 1.0, "pending_approvals": waits}


def pending(**args: Any) -> dict[str, Any]:
    return {"run_id": RUN, "step": "ship", "approval": "approval-1", "request": {"op": "POST", "target": "https://api.example.com/x", "args": args}}


def text(state: State, width: int = 100, height: int = 24, color: bool = False) -> str:
    return "\n".join(line(row, color) for row in frame(state, width, height))


@pytest.mark.parametrize("size", [(40, 10), (80, 24), (200, 60), (39, 10), (1, 1), (80, 9)])
@pytest.mark.parametrize("fx", list(EFFECTS))
def test_each_frame_has_the_size_of_the_window(size: tuple[int, int], fx: Any) -> None:
    events = [{"type": "call.APPLIED", "at": 1.0, "step": "日本語" * 30, "request": None, "error": "x" * 500}] * 50
    state = State(runs=[run(name="日本" * 40), *[run(f"r{index}") for index in range(90)]], selected=RUN, events=events, pending=pending(json={"a": "ä" * 900}), fx=fx)
    source = random.Random(1)
    for _ in range(40):
        move(state, *size, source)
        rows = frame(state, *size)
        assert len(rows) == size[1] and all(len(row) == size[0] for row in rows)


def test_a_wide_character_is_never_cut() -> None:
    assert line(fit(cells("a日本"), 4), False) == "a日…" and len(fit(cells("日本"), 2)) == 2
    assert line(fit(cells("日本"), 2), False) == " …"


def test_hostile_text_cannot_control_the_terminal() -> None:
    bad = "\x1b]0;x\x07\x1b[2J\r\n\x9b31m\u202eevil\u2028"
    event = {"type": "attempt.FAILED_CLEAN" + bad, "at": 1.0, "step": bad, "request": None, "error": bad}
    state = State(root=bad, runs=[run(name=bad)], selected=RUN, events=[event], pending=pending(json=bad), message=bad)
    shown = text(state) + plain(state)
    assert "evil" in shown and not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202e\u2028]", shown)


def test_the_approval_shows_the_action_or_says_that_it_is_cut() -> None:
    state = State(runs=[run()], selected=RUN, pending=pending(json={"name": "web-1"}))
    assert "POST https://api.example.com/x" in text(state) and "web-1" in text(state) and "action is longer" not in text(state)
    state.pending = pending(json="x" * 5000)
    assert "The action is longer. See all of it: unop logs" in text(state)
    state.pending = pending() | {"request": {"op": "POST", "target": "https://api.example.com/" + "a" * 200, "args": {}}}
    assert "The action is longer" in text(state)


def test_color_and_symbols() -> None:
    state = State(runs=[run()], selected=RUN)
    assert "\x1b[" in text(state, color=True) and "\x1b" not in text(state)
    assert all(line(row, False, unicode=False).isascii() for row in frame(state, 80, 20))


def test_particles_never_change_a_text() -> None:
    state = State(root="/work", runs=[run()], selected=RUN, fx="rain", events=[{"type": "run.RUNNING", "at": 1.0, "request": None}])
    before, source = text(state), random.Random(3)
    for _ in range(60):
        move(state, 100, 24, source)
        now = text(state)
        assert all(new == old for new, old in zip(now, before) if old not in " ")
    assert now != before
    state.fx = "off"
    move(state, 100, 24, source)
    assert not state.drops


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    app = App(tmp_path, "off")
    app.state.runs, app.state.selected, app.state.pending = [run(), run(OTHER, "SUCCEEDED", 0)], RUN, pending()
    calls: list[Any] = []
    monkeypatch.setattr(app, "unop", lambda *steps: calls.extend(steps))
    return app, calls


def press(app: App, *keys: str) -> None:
    for key in keys:
        app.key(key)


def test_a_decision_needs_y_and_keeps_its_target(app: Any) -> None:
    program, calls = app
    for keys in (("a", "n"), ("a", "\r"), ("a", "a"), ("a", "\x1b"), ("a", "\x1b[200~y\x1b[201~", "n"), ("\x1b[200~ay\x1b[201~",), ("b", "n"), ("y",)):
        press(program, *keys)
        assert not calls and program.state.prompt is None, keys
    press(program, "a")
    assert "approval-1" in str(program.state.prompt)
    program.state.pending, program.state.selected = pending() | {"approval": "approval-2"}, OTHER  # the list changed during the question
    press(program, "y")
    assert calls == [(("approve", "approval-1"), None), (("resume", RUN), None)]
    calls.clear()
    press(program, "d", "y")
    assert calls[0] == (("approve", "approval-2", "--deny"), None)


def test_the_other_keys(app: Any) -> None:
    program, calls = app
    press(program, "p", "r", "s", *"-x é", "\x7f", "\x1b[200~a\nb\x1b[201~", "\r", "b", "y")
    assert calls == [(("pause", RUN), None), (("resume", RUN), None), (("steer", RUN, "-"), "-x a b"), (("rollback", RUN), None)]
    press(program, "s", "\r", "s", "x", "\x1b")
    assert len(calls) == 4
    press(program, "\x1b[B")
    assert program.state.selected == OTHER
    press(program, "j", "n")
    assert program.state.selected == RUN
    press(program, "/", *"fx rain", "\r")
    assert program.state.fx == "rain"
    press(program, "/", *"fx", "\r")
    assert program.state.fx == "off"
    press(program, "/", *"fx fire", "\r")
    assert program.state.fx == "off" and "/fx" in program.state.message
    program.state.pending = pending(reason="ok?", driver="code") | {"request": {"connection": "ctx.approve", "op": "APPROVE", "target": "ship", "args": {"reason": "ok?", "driver": "code"}}}
    press(program, "a")
    assert program.state.prompt is None and "unop resume" in program.state.message
    program.state.pending = None
    press(program, "a")
    assert program.state.prompt is None and "no open approval" in program.state.message
    press(program, "q")
    assert not program.open


FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "ship"
# tools = ["note"]
# ///
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall

class Model:
    def spec(self, model):
        return RunnerSpec("model", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        await invoke(ToolCall("1", "note", {"text": "hello-world"}))
        return AgentDone("done", "m", {})

wf = Workflow(runner=Model())

@wf.tool(irreversible=True)
async def note(ctx, text: str) -> str:
    return text

@wf.step("work")
async def work(ctx) -> str:
    return await ctx.agent.run("go", tools=["note"])
'''


class Terminal:
    def __init__(self, folder: Path, *words: str, **env: str) -> None:
        self.main, side = pty.openpty()
        fcntl.ioctl(side, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 110, 0, 0))
        self.before = termios.tcgetattr(side)
        self.side, self.out = side, ""
        self.process = subprocess.Popen([sys.executable, "-m", "unop_tui.cli", "--workspace", str(folder / "work"), *words], stdin=side, stdout=side, stderr=side,
                                        env=environment(folder) | {"TERM": "xterm-256color", "PYTHONIOENCODING": "utf-8"} | env)

    def until(self, want: str | Callable[[], bool], seconds: float = 20) -> None:
        end = time.monotonic() + seconds
        while not (want in self.out if isinstance(want, str) else want()):
            assert time.monotonic() < end, f"no {want!r} in {self.out[-1500:]!r}"
            if select.select([self.main], [], [], 0.05)[0]:
                self.out += os.read(self.main, 65536).decode(errors="replace")

    def send(self, keys: str) -> None:
        os.write(self.main, keys.encode())

    def end(self) -> int:
        self.until(lambda: self.process.poll() is not None)
        time.sleep(0.05)
        while select.select([self.main], [], [], 0.05)[0]:
            self.out += os.read(self.main, 65536).decode(errors="replace")
        after = termios.tcgetattr(self.side)
        after[3] &= ~getattr(termios, "PENDIN", 0)  # macOS sets this bit itself: input waits for a new read
        assert after == self.before  # echo and line mode are back
        return int(self.process.returncode)


def environment(folder: Path) -> dict[str, str]:
    return {"HOME": str(folder / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}


@pytest.fixture
def folder(tmp_path: Path) -> Iterator[Path]:
    (tmp_path / "home/.config/unop").mkdir(parents=True)
    (tmp_path / "home/.config/unop/policy.toml").write_text('tools = ["note"]\n')
    (tmp_path / "work").mkdir()
    (tmp_path / "work/ship.py").write_text(FLOW)
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "ship.py"], cwd=tmp_path / "work", env=environment(tmp_path), capture_output=True, text=True)
    assert done.returncode == 75, done.stderr
    yield tmp_path


def state_of(folder: Path) -> str:
    with sqlite3.connect(folder / "work/.runtime/journal.db") as journal:
        return str(journal.execute("SELECT state FROM runs").fetchone()[0])


def test_approve_in_a_real_terminal(folder: Path) -> None:
    screen = Terminal(folder, "--fx", "snow")
    screen.until("hello-world")
    screen.send("a")
    screen.until("[y/N]")
    assert state_of(folder) == "WAITING_APPROVAL"
    screen.send("y")
    screen.until(lambda: state_of(folder) == "SUCCEEDED")
    screen.until("SUCCEEDED")
    screen.send("q")
    assert screen.end() == 0 and screen.out.endswith("\x1b[?25h\x1b[?1049l")


@pytest.mark.parametrize("number, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)])
def test_a_signal_restores_the_terminal(folder: Path, number: int, code: int) -> None:
    screen = Terminal(folder, "--fx", "stars")
    screen.until("hello-world")
    screen.process.send_signal(number)
    assert screen.end() == code and screen.out.endswith("\x1b[?2004l\x1b[?25h\x1b[?1049l")


def test_no_color(folder: Path) -> None:
    screen = Terminal(folder, NO_COLOR="1")
    screen.until("hello-world")
    screen.send("q")
    assert screen.end() == 0 and set(re.findall(r"\x1b\[[\d;]*m", screen.out)) <= {"\x1b[0m"}


def test_dumb_terminals_and_pipes_get_plain_text(folder: Path) -> None:
    screen = Terminal(folder, TERM="dumb")
    assert screen.end() == 0 and "\x1b" not in screen.out and "WAITING_APPROVAL" in screen.out
    done = subprocess.run([sys.executable, "-m", "unop_tui.cli", "--workspace", str(folder / "work"), "--fx", "rain"], env=environment(folder), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    assert done.returncode == 0 and "\x1b" not in done.stdout and "1 to approve" in done.stdout
    (folder / "empty").mkdir()
    done = subprocess.run([sys.executable, "-m", "unop_tui.cli", "--workspace", str(folder / "empty")], env=environment(folder), capture_output=True, text=True)
    assert "No runs." in done.stdout and not list((folder / "empty").iterdir())


def test_the_only_dependency_is_unop() -> None:
    data = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert data["project"]["dependencies"] == ["unop>=0.1.0"]


GHOSTTY = {"TERM": "xterm-ghostty"}
CODES = r"\x1b[\]_P^X]"  # the start of each code that has a text


def test_a_modern_terminal_gets_its_codes_and_loses_them_at_the_end(folder: Path) -> None:
    screen = Terminal(folder, "--url", "http://127.0.0.1:8321", **GHOSTTY)
    screen.until("hello-world")
    screen.until("\x1b]9;4;4;100\x1b\\")
    for code in ("\x1b[?2026h", "\x1b[?2026l", "\x1b[>5u", "\x1b]8;;http://127.0.0.1:8321\x1b\\", "\x1b]8;;file:///"):
        assert code in screen.out
    assert "\x1b]777;" not in screen.out  # the approval was open before the start
    screen.send("c")
    run_id = re.search(r"\d{8}-\d{6}-[0-9a-f]{8}", screen.out)
    assert run_id
    screen.until(f"\x1b]52;c;{base64.b64encode(run_id[0].encode()).decode()}\x1b\\")
    screen.send("c")
    screen.until(f"\x1b]52;c;{base64.b64encode(f'unop rollback {run_id[0]}'.encode()).decode()}\x1b\\")
    screen.send("g")
    screen.until("\x1b_Ga=T,f=100,q=2,")
    screen.send("a")  # the graph hides the action: no question before the person can see it
    screen.until("press a again")
    assert "[y/N]" not in screen.out
    screen.send("q")
    assert screen.end() == 0 and screen.out.endswith("\x1b\\\x1b[?2026l\x1b]8;;\x1b\\\x1b]9;4;0;0\x1b\\\x1b_Ga=d,d=I,i=7461,q=2\x1b\\\x1b[<u\x1b[0m\x1b[?2004l\x1b[?25h\x1b[?1049l")


@pytest.mark.parametrize("stop, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129), ("\x1b[99;5u", 130), ("\x1b[1089::99;133u", 130)])
def test_each_stop_resets_a_modern_terminal(folder: Path, stop: Any, code: int) -> None:
    screen = Terminal(folder, **GHOSTTY)
    screen.until("\x1b]9;4;4")
    screen.send(stop) if isinstance(stop, str) else screen.process.send_signal(stop)
    assert screen.end() == code
    assert screen.out.rindex("\x1b]9;4;0;0") > screen.out.rindex("\x1b]9;4;4") and screen.out.rindex("\x1b[<u") > screen.out.rindex("\x1b[>5u")
    assert screen.out.endswith("\x1b[?2004l\x1b[?25h\x1b[?1049l")


def test_the_plain_mode_sends_no_special_code(folder: Path) -> None:
    screen = Terminal(folder, UNOP_TERM="plain", **GHOSTTY)
    screen.until("hello-world")
    screen.send("g")
    screen.until("╭")
    screen.send("c")
    screen.until("no clipboard")
    screen.send("\x1b[A")
    screen.send("q")
    assert screen.end() == 0 and not re.search(CODES, screen.out) and "2026" not in re.sub(r"2026\d{4}-", "", screen.out) and "\x1b[>5u" not in screen.out


def test_an_error_resets_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr("unop_tui.cli.send", sent.append)
    main, side = pty.openpty()
    before = termios.tcgetattr(side)
    with pytest.raises(RuntimeError), terminal(side, TERMINALS["kitty"]):
        raise RuntimeError
    assert "\x1b]9;4;0;0" in sent[-1] and "\x1b[<u" in sent[-1] and sent[-1].endswith("\x1b[?1049l") and termios.tcgetattr(side)[:3] == before[:3]
    os.close(main), os.close(side)


def test_one_alert_for_each_approval() -> None:
    signals = Signals(TERMINALS["kitty"])
    state = State(runs=[run()])
    one, two = {"a1": ("unop: approve ship?", "POST x")}, {"a2": ("t", "b")}
    assert "]99;" not in signals.text(state, one, 0)  # it was open at the start
    assert signals.text(state, one | two, 1).count("d=0:p=title") == 1
    assert signals.text(state, one | two, 2) == signals.text(state, one, 3) == signals.text(state, one | two, 4) == ""
    needs = {"operator-r": ("t", "b")}
    assert "i=operator-r" in signals.text(state, needs, 5) and signals.text(state, needs, 6) == signals.text(state, {}, 7) == ""
    assert "i=operator-r" in signals.text(state, needs, 8)
    assert "9;4;4;100" in signals.text(state, needs, 60)  # the progress again, for a terminal that forgets it


def test_the_progress_of_the_tab() -> None:
    assert progress(State()) == "clear" and progress(State(runs=[run(), run(state="FAILED", waits=0)])) == "paused"
    assert progress(State(runs=[run(state="RUNNING", waits=0)])) == "busy" and progress(State(runs=[run(state="NEEDS_OPERATOR", waits=0)])) == "error"
    assert progress(State(runs=[run(state="SUCCEEDED", waits=0), run(state="FAILED", waits=0)])) == "clear"


def test_the_kitty_pane(app: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program, _ = app
    program.state.selected = OTHER
    press(program, "k")
    assert program.state.selected == RUN  # without --kitty-split, k moves
    program.split = True
    for name in ("KITTY_WINDOW_ID", "KITTY_LISTEN_ON"):
        monkeypatch.delenv(name, raising=False)
    press(program, "k")
    assert f"unop logs {RUN} -f" in program.state.message and program.done.empty()
    kitten = tmp_path / "kitten"
    kitten.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/words\nexit $FAIL\n')
    kitten.chmod(0o755)
    for name, value in {"KITTY_WINDOW_ID": "1", "KITTY_LISTEN_ON": "unix:/tmp/x", "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAIL": "0"}.items():
        monkeypatch.setenv(name, value)
    press(program, "k")
    assert program.done.get(timeout=10) == "the log is in the second pane"
    words = (tmp_path / "words").read_text().split("\n")
    assert words[:2] == ["@", "launch"] and f"--cwd={tmp_path}" in words and words[-4:] == ["logs", RUN, "-f", ""]
    monkeypatch.setenv("FAIL", "1")
    press(program, "k")
    assert program.done.get(timeout=10).startswith("kitten: ")


def test_the_command_graph(folder: Path) -> None:
    def graph(*words: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "unop_tui.cli", "graph", *words], env=environment(folder) | {"PYTHONIOENCODING": "utf-8"} | env, capture_output=True, text=True)

    file = str(folder / "work/ship.py")
    done = graph(file, **GHOSTTY)
    assert done.returncode == 0 and "\x1b" not in done.stdout and "AI agent" in done.stdout and "╭" in done.stdout
    done = graph(file, "--format", "kitty", UNOP_TERM="full", **GHOSTTY)  # a pipe never gets an image
    assert done.returncode == 0 and "\x1b" not in done.stdout and "cannot show an image" in done.stderr
    assert graph(file, PYTHONIOENCODING="ascii").stdout.isascii()
    assert graph(str(folder / "absent.py")).returncode == 1 and graph(file, UNOP_TERM="loud").returncode == 1
    screen = Terminal(folder, "graph", file, **GHOSTTY)
    assert screen.end() == 0
    assert screen.out.startswith("\x1b]133;A") and "\x1b_Ga=T,f=100,q=2,c=" in screen.out and screen.out.rstrip().endswith("\x1b]133;D;0\x1b\\")
    screen = Terminal(folder, "graph", file, NO_COLOR="1", **GHOSTTY)
    assert screen.end() == 0 and "\x1b_G" not in screen.out and not re.search(r"\x1b\[[\d;]*m", screen.out) and "╭" in screen.out
