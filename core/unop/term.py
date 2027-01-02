"""Color, symbols, and lines that fit for a terminal. A pipe, a file, and --json get plain text."""

import os
import re
import shutil
import sys
import unicodedata
from typing import TextIO

TONES = {"ok": "32", "warn": "33", "bad": "31", "dim": "2", "bold": "1", "read": "34", "run": "35", "live": "36"}
_OK, _WAIT, _BAD, _BACK, _LIVE, _NOTE, _ALERT = ("✓", "ok"), ("⏸", "warn"), ("✕", "bad"), ("↺", "dim"), ("●", "ok"), ("◆", "dim"), ("!", "warn")
MARKS = {
    **dict.fromkeys(("LIVE", "ALLOWED", "APPROVED", "SUCCEEDED", "APPLIED", "GRANTED", "CONSUMED", "HIT", "MATCH"), _OK),
    **dict.fromkeys(("WAITING_APPROVAL", "PENDING", "PAUSED", "SUSPENDED", "WOULD_ASK"), _WAIT),
    **dict.fromkeys(("BLOCKED", "DENIED", "FAILED", "FAILED_CLEAN", "FAILED_DIRTY", "UNDO_FAILED", "ROLLBACK_FAILED", "DIVERGED", "EXPIRED"), _BAD),
    **dict.fromkeys(("UNDONE", "ROLLED_BACK", "UNDOING", "ROLLING_BACK", "ABORTING"), _BACK),
    **dict.fromkeys(("RUNNING", "DISPATCHED"), _LIVE),
    **dict.fromkeys(("CACHED", "PLANNED", "STEERED", "CANCELLED", "WOULD_SEND"), _NOTE),
    **dict.fromkeys(("WARNING", "RETRY", "UNKNOWN", "NEEDS_OPERATOR", "IRREVERSIBLE", "STALE"), _ALERT),
}
WORDS = {"ALLOW": "ok", "ASK": "warn", "DENY": "bad", "IRREVERSIBLE": "warn"}
VERBS = {"GET": "read", "HEAD": "read", "POST": "ok", "PUT": "warn", "PATCH": "warn", "DELETE": "bad", "EXEC": "run"}
TRAIL = {"LIVE": "live", "UNDONE": "warn", "UNDOING": "warn"}  # on a trail, an undo and a read must not look like an applied change
ID = re.compile(r"[0-9a-f]{8}[0-9a-f-]{8,}", re.I)


def styled(stream: TextIO | None = None) -> bool:
    """NO_COLOR and UNOP_TERM=plain are first, then CLICOLOR_FORCE, then the type of the terminal."""
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR") or os.environ.get("UNOP_TERM") == "plain":
        return False
    if os.environ.get("CLICOLOR_FORCE", "0") not in ("", "0"):
        return True
    if sys.platform == "win32" and not os.environ.get("WT_SESSION"):  # an old console prints the codes
        return False
    return stream.isatty() and os.environ.get("TERM") != "dumb"


def _utf() -> bool:
    return "utf" in (sys.stdout.encoding or "").lower()


def paint(text: str, tone: str, stream: TextIO | None = None) -> str:
    return f"\x1b[{TONES[tone]}m{text}\x1b[0m" if text and styled(stream) else text


def mark(word: str, width: int = 0, state: str = "") -> str:
    """The word with its symbol and color, padded to the width. state: the word that selects the symbol."""
    if not styled():
        return word.ljust(width)
    symbol, tone = MARKS.get(state or word, ("·", "dim"))
    if not _utf():
        symbol = " "
    return paint(f"{symbol} {word.ljust(width)}", tone)


def head(text: str) -> str:
    """A table header. Its first column has the space of the symbol."""
    return paint(f"  {text}", "dim") if styled() else text


def plan(text: str) -> str:
    """Titles in bold, and the decisions of the policy in color."""
    if not styled():
        return text
    lines = [paint(line, "bold") if line and not line.startswith(" ") else
             re.sub(rf"(?<=  )({'|'.join(WORDS)})(?=  |$)", lambda found: paint(found[1], WORDS[found[1]]), line) for line in text.split("\n")]
    return "\n".join(lines)


def next_step(command: str) -> None:
    print(f"\n{paint('Next:', 'bold')} {command}")


def visible(text: str) -> str:
    """Text of somebody else, in one line. It cannot move the cursor, hide a row, or turn the direction of the text."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def printable(text: str) -> str:
    """visible(), but lines and tabs stay."""
    return re.sub(r"[^\n\t]+", lambda found: visible(found[0]), text)


def _width(text: str) -> int:
    return len(text) + sum(unicodedata.east_asian_width(c) in "WF" for c in text)


def _take(text: str, room: int) -> str:
    """The longest start of the text that fits."""
    for number, c in enumerate(text):
        room -= _width(c)
        if room < 0:
            return text[:number]
    return text


def _fit(text: str, room: int, end: int = 0) -> str:
    """The text, or its start, a mark for the cut, and at most 'end' columns of its end."""
    if room < 1 or _take(text, room) == text:
        return text if room > 0 else ""
    last = _take(text[:-room - 1:-1], end)[::-1]
    return _take(text, room - 1 - _width(last)) + ("…" if _utf() else "~") + last


def fold(text: str, stream: TextIO | None = None) -> str:
    """The complete text with new lines where a terminal would cut a word. It is for plain text: call it before paint. No character is lost."""
    if not (stream or sys.stdout).isatty() or os.environ.get("UNOP_TERM") == "plain":
        return text
    width, lines = max(20, shutil.get_terminal_size((100, 24)).columns - 1), []
    for line in text.split("\n"):
        found = re.match(r"( *)(?:\S+ {2,})?", line)
        assert found  # each part is optional
        column = len(found[0]) if len(found[0]) <= width // 3 else min(len(found[1]) + 4, width // 3)  # below the value, not below its name
        while _width(line.rstrip()) > width:
            start = _take(line, width)
            cut = max(start.rfind(c) for c in " /,") + 1
            cut = cut if cut > max(column, width // 2) else len(start)
            lines.append(line[:cut])
            line = " " * column + line[cut:]
        lines.append(line)
    return "\n".join(lines)


class Trail:
    """Events on a terminal: one line for each event, below a header for each step and origin. No event is left out.

    It cuts the text before it adds color: a color code has no width.
    """

    def __init__(self) -> None:
        self.step = self.origin = self.day = ""

    @staticmethod
    def wanted() -> bool:
        return sys.stdout.isatty() and os.environ.get("UNOP_TERM") != "plain"

    def _line(self, *pieces: tuple[str, str]) -> None:
        room, line, pieces = self.room, "", tuple(piece for piece in pieces if piece[0])
        for number, (text, tone) in enumerate(pieces, 1):
            text = text.rstrip() if number == len(pieces) else text
            text = _fit(text, room)
            room, line = room - _width(text), line + (paint(text, tone) if tone else text)
        print(line, flush=True)

    def show(self, step: str, word: str, detail: str, *, lead: str = "", day: str = "", pad: int = 10) -> None:
        self.room = max(20, shutil.get_terminal_size((100, 24)).columns - 1)  # some terminals wrap after a full line
        state = word.rpartition(".")[2]
        if word == "UNDONE" and (undone := re.fullmatch(r"(.+) for (call-\S+)", detail)):  # below the requests of its undo
            step, detail = f"undo:{undone[1]}", f"{step}  {undone[2]}"
        detail = "".join(c if c.isprintable() else "?" for c in detail)
        found = re.fullmatch(r"([A-Z]{3,}) ([a-z][a-z0-9+.-]*://[^/\s]+)?(.*)", detail)
        op, origin, detail = found.groups(default="") if found else ("", "", detail)
        if (step, day) != (self.step, self.day) or origin not in ("", self.origin):
            self._line((step, "bold"), (f"  {origin}" if origin else "", "dim"), (f"  {day}" if day != self.day else "", "dim"))
            self.step, self.origin, self.day = step, origin or self.origin, day
        symbol, tone = MARKS.get(state, ("·", "dim"))
        start = [(lead, "dim"), (f"  {symbol if _utf() else ' '} {word:<{pad}} ", TRAIL.get(state, tone)), (f"{op:<6} " if op else "", VERBS.get(op, "bold"))]
        room = self.room - sum(_width(text) for text, _ in start)
        if _width(detail) > room:
            detail = ID.sub(lambda id: _fit(id[0], 9), detail)
        [(target, rest)] = re.findall(r"^(.*?)((?:: |  | \().*)?$", detail)  # the reason of a refusal, or the arguments of a call
        target = _fit(target, room if rest.startswith("  ") else max(room - _width(rest), room // 2), room // 2)
        parts = re.split(r"((?:call-)?[0-9a-f]{8}(?:[0-9a-f-]{8,}|[…~]))", target + rest, flags=re.I)
        self._line(*start, *((part, "dim" if number % 2 else "") for number, part in enumerate(parts)))
