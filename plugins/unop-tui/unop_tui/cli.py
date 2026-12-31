"""The program unop-tui. It reads the journal. Each action starts the program unop, thus the same rules and checks apply."""

import argparse
import codecs
import contextlib
import json
import os
import queue
import random
import re
import select
import shutil
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from unop import storage
from unop.defaults.approval import added_driver
from unop.hooks import CLI
from unop.journal import Halted, Journal, UnsupportedFilesystem
from unop.term import styled

from . import graph, graphics, protocols
from .protocols import Features, safe
from .screen import EFFECTS, Prompt, State, cells, fit, frame, graph_area, line, move, plain

KEYS = {"\x1b[A": "up", "\x1b[B": "down", "\x1bOA": "up", "\x1bOB": "down", "k": "up", "j": "down"}
TOKEN = re.compile(r"\x1b\[200~.*?\x1b\[201~|\x1b\[[0-?]*[ -/]*[@-~]|\x1bO.|\x1b|.", re.S)
READ_S, FX_S = 0.5, 0.125
AGAIN_S = 10  # some terminals remove a progress bar that has no news
LIMIT = 100
IMAGE = 7461  # the number of the graph on the screen
WAITS = ("SELECT p.approval_id, c.request, r.run_id, r.workflow_id FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a USING (attempt_id) JOIN runs r USING (run_id)"
         " WHERE p.state = 'PENDING' AND p.expires_at > unixepoch() AND r.state = 'WAITING_APPROVAL' AND r.control != 'kill'")


class Reader:
    """Read the journal only if it has a new event."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._journal: Journal | None = None
        self._seen: object = None
        self.files: dict[str, str] = {}  # the workflow file of each run
        self.waits: dict[str, tuple[str, str]] = {}  # what a person must do: a key, and the title and text of its alert
        self.remote = bool(os.environ.get("SSH_CONNECTION"))

    def read(self, state: State) -> bool:
        """Update the state. True: something changed."""
        if self._journal is None:
            if not storage.exists(self.root / ".runtime"):
                return False
            self._journal = storage.journal(self.root / ".runtime")
        try:
            last = self._journal.connection.execute("SELECT max(seq) FROM events").fetchone()[0]
            halted = self._halted()
            if (last, halted, state.selected) == self._seen:
                return False
            state.runs, state.halted = self._journal.recent(LIMIT), halted
            if state.selected not in [run["run_id"] for run in state.runs]:
                state.selected = state.runs[0]["run_id"] if state.runs else ""
            state.events = self._journal.events(state.selected, 0) if state.selected else []
            state.pending = self._pending(state)
            self._others(state)
        except sqlite3.OperationalError as error:  # a different process writes now
            state.message = f"the journal is busy: {error}"
            return True
        self._seen = (last, halted, state.selected)
        return True

    def _halted(self) -> bool:
        assert self._journal
        try:
            self._journal.check_halt()
        except Halted:
            return True
        return False

    def _pending(self, state: State) -> dict[str, Any] | None:
        assert self._journal
        rows = self._journal.connection.execute(f"{WAITS} AND a.run_id = ? ORDER BY p.rowid", (state.selected,)).fetchall()
        return next((dict(event) for row in rows for event in state.events if event.get("approval") == row[0] and event.get("request")), None)


    def _others(self, state: State) -> None:
        """The workflow file of each run, and all that waits for a person."""
        assert self._journal
        paths = self._journal.connection.execute("SELECT run_id, workflow_path FROM runs ORDER BY rowid DESC LIMIT ?", (LIMIT,)).fetchall()
        self.files = {row[0]: row[1] for row in paths}
        state.paths = {run: protocols.file_url(path, self.remote) for run, path in self.files.items()}
        self.waits = {row[0]: (f"unop: approve {row[3]}?", " ".join(str(json.loads(row[1]).get(part, "")) for part in ("op", "target")))
                      for row in self._journal.connection.execute(f"{WAITS} ORDER BY p.rowid")}
        self.waits |= {f"operator-{run['run_id']}": (f"unop: {run['workflow_id']} needs you", f"The effect of a call is unknown. Run {run['run_id']}")
                       for run in state.runs if run["state"] == "NEEDS_OPERATOR"}


class Signals:
    """The progress in the tab, and one alert for each thing that waits for a person."""

    def __init__(self, features: Features) -> None:
        self.features = features
        self.seen: set[str] | None = None
        self.last: tuple[str, float] = ("clear", 0)

    def text(self, state: State, waits: Mapping[str, tuple[str, str]], now: float) -> str:
        out = ""
        if self.seen is None:  # the person looks at the screen now
            self.seen = set(waits)
        for name in waits.keys() - self.seen:
            out += protocols.notification(self.features.notify, name, *waits[name])
        self.seen = {name for name in self.seen if not name.startswith("operator-")} | waits.keys()  # a run can need its operator again
        word = progress(state)
        if self.features.progress and (word != self.last[0] or word != "clear" and now - self.last[1] >= AGAIN_S):
            self.last = (word, now)
            out += protocols.progress(word, 100 if word in ("paused", "error") else 0)
        return out


def progress(state: State) -> protocols.Progress:
    if any(run["pending_approvals"] for run in state.runs):
        return "paused"
    if state.runs and state.runs[0]["state"] in ("FAILED", "NEEDS_OPERATOR", "ROLLBACK_FAILED"):  # an old failure is not news
        return "error"
    return "busy" if any(run["state"] in ("RUNNING", "ROLLING_BACK") for run in state.runs) else "clear"


class App:
    def __init__(self, root: Path, fx: str, features: Features = protocols.PLAIN, url: str = "", split: bool = False) -> None:
        self.state = State(root=str(root), fx=fx, url=url)  # type: ignore[arg-type]
        self.features, self.split = features, split
        self.out = ""  # codes for the terminal, for the next frame
        self.copied = ""
        self.plan: tuple[str, graph.Graph] | None = None  # the run and its graph
        self.plans: queue.SimpleQueue[tuple[str, graph.Graph | str]] = queue.SimpleQueue()
        self.shows = False  # the graph is open
        self.reader = Reader(root)
        self.root = root
        self.done: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.open = True

    def unop(self, *steps: tuple[Sequence[str], str | None]) -> None:
        """Start each command after the one before it was successful. The commands continue if this program ends."""
        def work() -> None:
            for words, text in steps:
                with tempfile.TemporaryFile("w+") as out:  # not a pipe: a closed pipe would stop a run
                    child = subprocess.Popen([*CLI, *words], cwd=self.root, start_new_session=True, stdout=out, stderr=out, encoding="utf-8",
                                             stdin=subprocess.DEVNULL if text is None else subprocess.PIPE)
                    child.communicate(text)
                    out.seek(0)
                    lines = [found for found in out.read().splitlines() if found.strip()]
                last = next((found for found in reversed(lines) if found.startswith("unop: ") or "error  " in found), lines[-1] if lines else "")
                self.done.put(f"unop {words[0]}: {'ok' if child.returncode in (0, 75) else safe(last).strip()[:300]}")
                if child.returncode:
                    return
        self.state.message = f"unop {steps[0][0][0]} ..."
        threading.Thread(target=work, daemon=True).start()

    def toggle(self) -> None:
        self.shows = not self.shows
        self.plan, self.state.graph = None, None
        if self.shows:
            self.load()

    def load(self) -> None:
        """Read the plan in the background. It can need a second."""
        run, path = self.state.selected, self.reader.files.get(self.state.selected)
        if not path:
            self.shows, self.state.message = False, "this run has no workflow file"
            return
        self.plan, self.state.graph = (run, graph.Graph("", {}, [])), [cells("  unop check ...", "dim")]

        def work() -> None:
            try:
                self.plans.put((run, graph.read(Path(path))))
            except graph.GraphError as error:
                self.plans.put((run, f"no graph: {error}"))
        threading.Thread(target=work, daemon=True).start()

    def loaded(self) -> None:
        """Take the plan that the background has. A plan of a run that is not selected now has no use."""
        while not self.plans.empty():
            run, found = self.plans.get()
            if not self.shows or run != self.state.selected:
                continue
            if isinstance(found, str):
                self.shows, self.state.graph, self.state.message = False, None, found
            else:
                self.plan = run, found
        if self.shows and self.plan and self.plan[0] != self.state.selected:
            self.load()

    def copy(self) -> None:
        """First the run ID, then the command that undoes the run."""
        run = self.state.selected
        text = f"unop rollback {shlex.quote(run)}" if self.copied == run else run
        self.copied = text
        if not self.features.clipboard:
            self.state.message = f"this terminal has no clipboard for programs: {text}"
        elif code := protocols.copy(text):
            self.out += code
            self.state.message = f"sent to the clipboard: {text}" + ("" if text != run else "   c again: the rollback command")

    def pane(self) -> None:
        """The live log of the run beside this screen."""
        run = self.state.selected
        words = protocols.split(os.environ, shutil.which("kitten"), self.root, [*CLI, "logs", run, "-f"])
        if words is None:
            self.state.message = f"a second pane needs Kitty with allow_remote_control and listen_on. In a different terminal: unop logs {run} -f"
            return

        def work() -> None:
            try:
                done = subprocess.run(words, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=10, start_new_session=True)
                self.done.put("the log is in the second pane" if done.returncode == 0 else f"kitten: {safe(done.stderr).strip()[:300]}")
            except (OSError, subprocess.TimeoutExpired) as error:
                self.done.put(f"kitten: {safe(str(error))[:300]}")
        threading.Thread(target=work, daemon=True).start()

    def _select(self, step: int) -> None:
        ids = [run["run_id"] for run in self.state.runs]
        if ids:
            index = ids.index(self.state.selected) if self.state.selected in ids else 0
            self.state.selected = ids[max(0, min(len(ids) - 1, index + step))]

    def key(self, key: str) -> None:
        state = self.state
        if key == "\x03":  # the Kitty keyboard protocol sends Ctrl+C as a key, not as a signal
            raise SystemExit(130)
        if state.prompt:
            return self._prompt(key)
        run, pending = state.selected, state.pending
        state.message = ""
        if self.shows and pending and key in ("a", "d"):  # a person must see the action before the question
            self.toggle()
            state.message = f"read the action, then press {key} again"
            return
        match KEYS.get(key, key):
            case "up" if key == "k" and self.split:
                if run:
                    self.pane()
            case "up":
                self._select(-1)
            case "down":
                self._select(1)
            case "n":
                waits = [item["run_id"] for item in state.runs if item["pending_approvals"]]
                if waits:
                    state.selected = waits[(waits.index(run) + 1) % len(waits)] if run in waits else waits[0]
            case "q":
                self.open = False
            case "g" if run or self.shows:
                self.toggle()
            case "c" if run:
                self.copy()
            case "/":
                state.prompt = Prompt("/", ("command",))
            case "a" | "d" if not pending:
                state.message = "this run has no open approval"
            case "a" if pending and added_driver(pending["request"]) is not None:
                state.message = f"an approval driver must decide. In a terminal: unop resume {run}. d denies"
            case "a" if pending:
                state.prompt = Prompt(f"Approve {pending['request']['op']} {pending['request']['target']}?", ("approve", pending["approval"], run), True)
            case "d" if pending:
                state.prompt = Prompt(f"Deny {pending['request']['op']} {pending['request']['target']}?", ("deny", pending["approval"], run), True)
            case "s" if run:
                state.prompt = Prompt("Directive for the next agent call:", ("steer", run))
            case "p" if run:
                self.unop((("pause", run), None))
            case "r" if run:
                self.unop((("resume", run), None))
            case "b" if run:
                state.prompt = Prompt(f"Undo the changes of run {run}?", ("rollback", run), True)

    def _prompt(self, key: str) -> None:
        prompt = self.state.prompt
        assert prompt
        if key.startswith("\x1b[200~"):  # pasted text is never an answer
            if not prompt.confirm:
                prompt.text += safe(key[6:-6])
        elif prompt.confirm:
            self.state.prompt = None
            if key in ("y", "Y"):
                self._do(prompt)
            else:
                self.state.message = "no change"
        elif key in ("\r", "\n"):
            self.state.prompt = None
            self._do(prompt)
        elif key == "\x1b":
            self.state.prompt = None
        elif key in ("\x7f", "\b"):
            prompt.text = prompt.text[:-1]
        elif key.isprintable():
            prompt.text += key

    def _do(self, prompt: Prompt) -> None:
        match prompt.action:
            case ("approve", approval, run):
                self.unop((("approve", approval), None), (("resume", run), None))
            case ("deny", approval, run):
                self.unop((("approve", approval, "--deny"), None), (("resume", run), None))
            case ("rollback", run):
                self.unop((("rollback", run), None))
            case ("steer", run) if prompt.text.strip():
                self.unop((("steer", run, "-"), prompt.text))
            case ("command",):
                self._command(prompt.text.split())

    def _command(self, words: Sequence[str]) -> None:
        match words:
            case ["q" | "quit"]:
                self.open = False
            case ["fx"]:
                self.state.fx = "off" if self.state.fx != "off" else "snow"
            case ["fx", name] if name in EFFECTS:
                self.state.fx, self.state.drops = name, []  # type: ignore[assignment]
            case _:
                self.state.message = f"commands: /fx {'|'.join(EFFECTS)}, /quit"


def send(text: str) -> None:
    data = text.encode(sys.stdout.encoding or "utf-8", "replace")
    while data:
        data = data[os.write(1, data):]


@contextlib.contextmanager
def guarded(restore: Callable[[], None]) -> Iterator[None]:
    """Each way out calls restore, also SIGTERM and SIGHUP."""
    def leave(number: int, _: object) -> None:
        raise SystemExit(128 + number)

    handlers = {number: signal.signal(number, leave) for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    handlers[signal.SIGTSTP] = signal.signal(signal.SIGTSTP, signal.SIG_IGN)  # a stopped program would leave the terminal in this mode
    try:
        yield
    finally:
        for number in handlers:
            signal.signal(number, signal.SIG_IGN)  # a second signal must not stop this block
        restore()
        for number, handler in handlers.items():
            signal.signal(number, handler)


@contextlib.contextmanager
def terminal(fd: int, features: Features = protocols.PLAIN) -> Iterator[None]:
    """The alternate screen."""
    before = termios.tcgetattr(fd)

    def restore() -> None:
        with contextlib.suppress(OSError):
            send(protocols.reset(features, IMAGE) + "\x1b[0m\x1b[?2004l\x1b[?25h\x1b[?1049l")
        with contextlib.suppress(termios.error):
            termios.tcsetattr(fd, termios.TCSADRAIN, before)

    with guarded(restore):
        tty.setcbreak(fd)
        send("\x1b[?1049h\x1b[?25l\x1b[?2004h\x1b[2J" + (protocols.KEYS_ON if features.keyboard else ""))
        yield


def picture(app: App, size: tuple[int, int]) -> str:
    """Put the graph into the state as text, or return the codes of its image."""
    if not (app.shows and app.plan and app.plan[1].nodes):
        return ""
    first, columns, rows = graph_area(*size)
    found = graph.live(app.plan[1], app.state.events)
    if app.features.graphics and not os.environ.get("NO_COLOR") and graphics.supported(found) and (made := graphics.render(found, columns)):
        png, wide, high = made
        scale = min(1, columns / wide, rows / high)
        if scale >= 0.5:  # a smaller text is hard to read
            app.state.graph = []
            return f"\x1b[{first + 1};1H" + protocols.image(png, max(1, int(wide * scale)), max(1, int(high * scale)), IMAGE)
    app.state.graph = graph.draw(found, columns)
    return ""


def loop(app: App, fd: int) -> None:
    color, features = not os.environ.get("NO_COLOR"), app.features
    unicode = "utf" in (sys.stdout.encoding or "").lower()
    source, decoder, waiting = random.Random(), codecs.getincrementaldecoder("utf-8")("replace"), ""
    shown: list[str] = []
    size = (0, 0)
    signals, image, wanted = Signals(features), "", ""
    drawn: object = None
    while app.open:
        while not app.done.empty():
            app.state.message = app.done.get()
        app.loaded()
        app.reader.read(app.state)
        if (now := shutil.get_terminal_size()) != size:
            size, shown, image = now, [], ""
            send("\x1b[2J")
        if app.state.fx != "off" or app.state.drops:
            move(app.state, *size, source)
        if (inputs := (size, app.shows, id(app.plan), id(app.state.events))) != drawn:
            wanted, drawn = picture(app, size), inputs
        lines = [line(row, color, unicode, features.links) for row in frame(app.state, *size)]
        text = "".join(f"\x1b[{index + 1};1H{text}" for index, text in enumerate(lines) if index >= len(shown) or shown[index] != text)
        if wanted != image:
            text += (protocols.remove(IMAGE) if image else "") + wanted
            image = wanted
        shown = lines
        if text:
            send(protocols.SYNC_ON + text + protocols.SYNC_OFF if features.sync else text)
        if extra := signals.text(app.state, app.reader.waits, time.monotonic()) + app.out:
            app.out = ""
            send(extra)
        if not select.select([fd], [], [], READ_S if app.state.fx == "off" else FX_S)[0]:
            if waiting == "\x1b":  # the key Escape
                app.key(waiting)
                waiting = ""
            continue
        raw = os.read(fd, 65536)
        if not raw:  # the terminal is gone
            return
        waiting += decoder.decode(raw)
        while waiting and app.open:
            if waiting == "\x1b" or (waiting.startswith("\x1b[200~") and "\x1b[201~" not in waiting) or re.fullmatch(r"\x1b(?:\[[0-?]*[ -/]*|O)", waiting):
                break  # the rest comes with the next read
            found = TOKEN.match(waiting)
            assert found
            waiting = waiting[found.end():]
            if key := protocols.key(found[0]):
                app.key(key)


def show(path: Path, format: str, features: Features) -> int:
    """The command graph."""
    found = graph.read(path)
    columns = shutil.get_terminal_size((100, 24)).columns
    image = format != "unicode" and features.graphics and (format == "kitty" or not os.environ.get("NO_COLOR") and graphics.supported(found))
    if format == "kitty" and not features.graphics:
        print("unop-tui: this output cannot show an image. UNOP_TERM=full sends it to a terminal that this program does not know", file=sys.stderr)
    made = graphics.render(found, columns - 2) if image else None
    if made and made[1] <= columns:
        body = protocols.image(*made)
    else:
        unicode = "utf" in (sys.stdout.encoding or "").lower()
        rows = [fit(row, columns) if sys.stdout.isatty() and len(row) > columns else row for row in graph.draw(found, columns)]
        body = "\n".join(line(row, styled(), unicode).rstrip() for row in rows)
    title, notes = found.name, "".join(f"\n{note}" for note in graph.captions(found))
    body += notes
    text = protocols.zone(title, body, int(found.problems > 0)) if features.zones else f"{title}\n{body}\n"
    sys.stdout.flush()
    with guarded(lambda: None if done else send(protocols.ST) if features else None):
        done = False
        send(text)
        done = True
    if found.problems:
        print(f"unop-tui: 'unop check' finds {found.problems} problem{'s' if found.problems > 1 else ''} in {path}", file=sys.stderr)
    return int(found.problems > 0)


def address(text: str) -> str:
    if not text.startswith(("http://", "https://")) or not protocols.link(text):
        raise argparse.ArgumentTypeError("it must start with http:// or https://")
    return text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="unop-tui", description="Live runs and approvals of one workspace. Press q to stop. The runs continue.")
    parser.add_argument("--workspace", type=Path, default=Path(), metavar="DIR", help="default: this directory")
    parser.add_argument("--fx", choices=list(EFFECTS), default="off", help="particles in the background. Default: off")
    parser.add_argument("--url", type=address, metavar="URL", help="the address of unop-daemon or unop-studio. Each run ID is then a link to it")
    parser.add_argument("--kitty-split", action="store_true", help="the key k opens the live log of the run in a second pane of Kitty")
    drawing = parser.add_subparsers(dest="command", metavar="graph").add_parser("graph", help="show the steps, approvals, and branches of a workflow. It executes no user code")
    drawing.add_argument("workflow", type=Path)
    drawing.add_argument("--format", choices=["auto", "kitty", "unicode"], default="auto", help="kitty: an image. Default: an image if the terminal can show it")
    args = parser.parse_args(argv)
    try:
        features = protocols.detect(os.environ, sys.stdout.isatty())
        if args.command:
            return show(args.workflow, args.format, features)
        if not args.workspace.is_dir():
            parser.error(f"{args.workspace} is not a directory")
        app = App(args.workspace.resolve(), args.fx, features, args.url or "", args.kitty_split)
        app.reader.read(app.state)
        if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.environ.get("TERM", "dumb") == "dumb":
            print(plain(app.state))
            return 0
        with terminal(sys.stdin.fileno(), features):
            loop(app, sys.stdin.fileno())
    except (OSError, ValueError, graph.GraphError, sqlite3.Error, UnsupportedFilesystem) as error:
        print(f"unop-tui: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
