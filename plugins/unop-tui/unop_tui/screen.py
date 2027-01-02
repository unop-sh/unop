"""The frame. Pure functions: a state and a size give lines of text. No terminal is necessary."""

import random
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

from unop.term import MARKS, TONES

from .protocols import LINK_OFF, link, safe

type Fx = Literal["off", "snow", "stars", "rain"]

EFFECTS: Mapping[str, tuple[str, float, float]] = {"off": ("", 0, 0), "snow": ("*.·", 0.02, 0.35), "stars": ("·.+", 0.015, 0), "rain": ("|'", 0.03, 1.6)}
HELP = "q quit  ↑↓ select  a approve  d deny  s steer  p pause  r resume  b rollback  n next  g graph  c copy  / more"
LIST = 3  # rows of the list while the graph is open
MIN_WIDTH, MIN_HEIGHT = 40, 10


class Cell(NamedTuple):
    char: str  # "" behind a wide character
    tone: str = ""
    link: str = ""  # an address


@dataclass
class Prompt:
    """confirm: y or n for one action. text: a line that the person writes."""

    label: str
    action: tuple[str, ...]  # the action keeps its target, also if the list changes
    confirm: bool = False
    text: str = ""


@dataclass
class State:
    root: str = ""
    runs: Sequence[Mapping[str, Any]] = ()
    selected: str = ""  # a run ID
    events: Sequence[Mapping[str, Any]] = ()
    pending: Mapping[str, Any] | None = None  # the first open approval of the selected run
    halted: bool = False
    message: str = ""
    prompt: Prompt | None = None
    paths: Mapping[str, str] = field(default_factory=dict)  # the address of the workflow of each run
    url: str = ""  # the address of unop-daemon or unop-studio
    graph: list[list[Cell]] | None = None  # the graph of the selected run. Empty: an image is there
    fx: Fx = "off"
    tick: int = 0
    drops: list[tuple[float, float, str]] = field(default_factory=list)  # column, row, character


def cells(text: str, tone: str = "", link: str = "") -> list[Cell]:
    found: list[Cell] = []
    for char in unicodedata.normalize("NFC", safe(text)):
        if unicodedata.combining(char):
            continue
        found.append(Cell(char, tone, link))
        if unicodedata.east_asian_width(char) in "WF":
            found.append(Cell("", tone, link))
    return found


def fit(row: Sequence[Cell], width: int) -> list[Cell]:
    """Exactly width cells. A cut ends with an ellipsis."""
    if len(row) <= width:
        return [*row, *[Cell(" ")] * (width - len(row))]
    cut = list(row[:width - 1])
    if row[width - 1][0] == "":  # a wide character does not fit in the last cell
        cut[-1] = Cell(" ")
    return [*cut, Cell("…", "dim")]


def _state(word: str, width: int) -> list[Cell]:
    symbol, tone = MARKS.get(word, ("·", "dim"))
    return cells(f"{symbol} {word.ljust(width)}", tone)


def _runs(state: State, width: int, height: int) -> list[list[Cell]]:
    index = next((i for i, run in enumerate(state.runs) if run["run_id"] == state.selected), 0)
    first = max(0, min(index - height // 2, len(state.runs) - height))
    rows = []
    for run in state.runs[first:first + height]:
        chosen = run["run_id"] == state.selected
        waits = f"  {run['pending_approvals']} to approve" if run["pending_approvals"] else ""
        rows.append([*cells("> " if chosen else "  ", "bold"), *_state(run["state"], 16), *cells(f"  {time.strftime('%m-%d %H:%M', time.localtime(run['created_at']))}  ", "dim"),
                     *cells(str(run["workflow_id"]), "bold" if chosen else "", state.paths.get(run["run_id"], "")), *cells(waits, "warn"), *cells("  "), *cells(run["run_id"], "dim", state.url)])
    return rows or [cells("  No runs. Start one: unop run workflow.py", "dim")]


def _pending(pending: Mapping[str, Any], width: int, height: int) -> list[list[Cell]]:
    """The full action. If it does not fit, the frame says so."""
    request = pending["request"]
    text = safe(request["args"])
    room = max(1, height - 3) * (width - 4)
    lines = [text[start:start + width - 4] for start in range(0, min(len(text), room), width - 4)]
    rows = [cells(f"Approval needed: step {pending['step']}", "warn"), cells(f"  {request['op']} {request['target']}", "bold"), *(cells(f"  {line}") for line in lines)]
    if len(text) > room or len(cells(f"  {request['op']} {request['target']}")) > width:
        rows.append(cells(f"  The action is longer. See all of it: unop logs {pending['run_id']} --jsonl", "bad"))
    return rows


def _event(event: Mapping[str, Any]) -> list[Cell]:
    kind = str(event["type"])
    request = event.get("request")
    detail = event.get("error") or event.get("message") or (f"{request['op']} {request['target']}" if isinstance(request, dict) else "")
    return [*cells(time.strftime("%H:%M:%S  ", time.localtime(event["at"])), "dim"), *cells(kind.ljust(24), MARKS.get(kind.partition(".")[2], ("", ""))[1]),
            *cells(f" {event.get('step') or '-'}  "), *cells(str(detail), "dim")]


def frame(state: State, width: int, height: int) -> list[list[Cell]]:
    if width < MIN_WIDTH or height < MIN_HEIGHT:
        return [fit(cells("unop-tui: make the window larger" if row == 0 else ""), width) for row in range(height)]
    waiting = sum(run["pending_approvals"] for run in state.runs)
    head = [*cells(" unop  ", "bold"), *cells(state.root, "dim"), *cells("  " if state.url else ""), *cells(state.url, "dim", state.url), *cells(f"  {waiting} to approve" if waiting else "", "warn"),
            *cells("  STOPPED: 'unop rearm' permits runs again" if state.halted else "", "bad")]
    body = height - 4
    top = LIST if state.graph is not None else max(3, min(len(state.runs) or 1, body // 2))
    rows = [head, [], *_runs(state, width, top)]
    rows += [[]] * (2 + top - len(rows)) + [cells("─" * width, "dim")]
    left = height - 1 - len(rows) - 1
    if state.graph is not None:
        rows += state.graph[:left] if len(state.graph) <= left else [*state.graph[:left - 1], cells("  The graph is longer. See all of it: unop-tui graph FILE", "warn")]
    detail = _pending(state.pending, width, max(4, left // 2))[:left] if state.pending and state.graph is None else []
    rows += detail
    room = left - len(detail) if state.graph is None else 0
    rows += [_event(event) for event in list(state.events)[-room:]] if room > 0 else []
    rows += [[]] * (height - 2 - len(rows))
    if state.prompt:
        rows.append([*cells(f" {state.prompt.label} ", "warn"), *cells("[y/N]" if state.prompt.confirm else state.prompt.text + "_", "bold")])
    else:
        rows.append(cells(f" {state.message}", "warn"))
    rows.append(cells(f" {HELP}", "dim"))
    grid = [fit(row, width) for row in rows[:height]]
    for column, row, char in state.drops:  # only on cells that have no text near them
        x, y = int(column), int(row)
        if 1 < y < height - 2 and 0 < x < width - 1 and all(grid[y][near].char == " " for near in (x - 1, x, x + 1)):
            grid[y][x] = Cell(char, "dim")
    return grid


def move(state: State, width: int, height: int, source: random.Random) -> None:
    """The next position of each particle."""
    chars, density, speed = EFFECTS[state.fx]
    want = int(width * height * density)
    state.tick += 1
    if state.fx == "stars":
        state.drops = [drop for drop in state.drops if drop[0] < width and drop[1] < height and source.random() > 0.05]
    else:
        drift = 0.3 if state.fx == "snow" else 0
        state.drops = [((x + source.uniform(-drift, drift)) % width, y + speed, char) for x, y, char in state.drops if y + speed < height and x < width]
    new = min(want - len(state.drops), max(1, want // 12))
    state.drops += [(source.random() * width, source.random() * height if state.fx == "stars" else 0.0, source.choice(chars)) for _ in range(new)]
    if not want:
        state.drops = []


ASCII = str.maketrans({"─": "-", "│": "|", "↑": "^", "↓": "v", "▼": "v", "…": "~"} | dict.fromkeys("╭╮╰╯├┤┬┴┼", "+"))


def line(row: Sequence[Cell], color: bool, unicode: bool = True, links: bool = False) -> str:
    out, last, address = [], "", ""
    for char, tone, target in row:
        if links and target != address:
            out.append((LINK_OFF if address else "") + link(target))
            address = target
        if color and tone != last:
            out.append("\x1b[0m" + (f"\x1b[{TONES[tone]}m" if tone else ""))
            last = tone
        out.append(char if unicode or char.isascii() else found if (found := char.translate(ASCII)).isascii() else "?" if char.isalnum() else " ")
    return "".join(out) + ("\x1b[0m" if last else "") + (LINK_OFF if address else "")


def graph_area(width: int, height: int) -> tuple[int, int, int]:
    """The first row, the columns, and the rows that the frame has for the graph."""
    return LIST + 3, width, height - LIST - 5


def plain(state: State) -> str:
    """The text for a pipe, a file, or a terminal without codes."""
    rows = [f"unop {safe(state.root)}" + ("  STOPPED" if state.halted else "")]
    rows += [f"{run['run_id']}  {run['state']:<16}  {run['pending_approvals']} to approve  {safe(run['workflow_id'])}" for run in state.runs] or ["No runs."]
    return "\n".join(rows)
