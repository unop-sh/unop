"""Which codes the terminal knows, and the text of each code. Pure functions: nothing here writes.

A workflow, a model, or a server can choose the text. Each encoder thus removes the control characters itself.
"""

import base64
import json
import re
import socket
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

type Notify = Literal["", "9", "99", "777"]
type Progress = Literal["clear", "normal", "error", "busy", "paused"]

ST = "\x1b\\"
MAX_NOTE = 200  # characters of one title or body
MAX_COPY = 74_994  # bytes. Their base64 text is the largest that common terminals take
STATES: Mapping[Progress, int] = {"clear": 0, "normal": 1, "error": 2, "busy": 3, "paused": 4}
CHUNK = 4096
SYNC_ON, SYNC_OFF = "\x1b[?2026h", "\x1b[?2026l"
KEYS_ON, KEYS_OFF = "\x1b[>5u", "\x1b[<u"  # 1: Escape is a different key from a code. 4: also the key of the standard layout
LINK_OFF = f"\x1b]8;;{ST}"


@dataclass(frozen=True)
class Features:
    name: str = "plain"
    sync: bool = False
    progress: bool = False
    notify: Notify = ""
    links: bool = False
    zones: bool = False
    clipboard: bool = False
    keyboard: bool = False
    graphics: bool = False

    def __bool__(self) -> bool:
        return self != PLAIN


PLAIN = Features()
_BASE = Features("xterm", sync=True, links=True, zones=True, clipboard=True)  # an unknown code of these kinds has no effect in xterm.js
TERMINALS: Mapping[str, Features] = {
    "ghostty": replace(_BASE, name="ghostty", progress=True, notify="777", keyboard=True, graphics=True),
    "kitty": replace(_BASE, name="kitty", progress=True, notify="99", keyboard=True, graphics=True),
    "wezterm": replace(_BASE, name="wezterm", progress=True, notify="777", keyboard=True, graphics=True),
    "iterm2": replace(_BASE, name="iterm2", progress=True, notify="9", keyboard=True),
    "windows-terminal": replace(_BASE, name="windows-terminal", progress=True),
    "vscode": replace(_BASE, name="vscode", progress=True),
    "tabby": replace(_BASE, name="tabby"),
    "xterm": _BASE,
    "multiplexer": replace(_BASE, name="multiplexer", zones=False),  # tmux and screen keep the other codes for themselves
}
_PROGRAMS = {"ghostty": "ghostty", "wezterm": "wezterm", "iterm.app": "iterm2", "tabby": "tabby", "vscode": "vscode"}


def detect(env: Mapping[str, str], tty: bool) -> Features:
    """TERM and TERM_PROGRAM are first: a terminal gives its other variables to each program that it starts, also to a different terminal."""
    mode = env.get("UNOP_TERM") or "auto"
    if mode not in ("plain", "auto", "full"):
        raise ValueError("UNOP_TERM must be plain, auto, or full")
    term, program = env.get("TERM", ""), env.get("TERM_PROGRAM", "").lower()
    if not tty or mode == "plain" or term in ("", "dumb"):
        return PLAIN
    if any(env.get(name) for name in ("TMUX", "STY", "ZELLIJ")) or term.startswith(("tmux", "screen")):
        name = "multiplexer"
    elif term in ("xterm-kitty", "xterm-ghostty"):
        name = term.removeprefix("xterm-")
    elif program in _PROGRAMS:
        name = _PROGRAMS[program]
    elif env.get("WT_SESSION"):
        name = "windows-terminal"
    elif env.get("GHOSTTY_RESOURCES_DIR"):
        name = "ghostty"
    elif env.get("KITTY_WINDOW_ID"):
        name = "kitty"
    else:
        name = "xterm" if term.startswith("xterm") else "plain"
    found = TERMINALS.get(name, PLAIN)
    return Features(name, True, True, found.notify or "9", True, True, True, True, True) if mode == "full" else found


def safe(value: object) -> str:
    """One line without control characters: a model or a server can send codes that change the terminal."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return "".join(" " if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") else char for char in text)


def osc(body: str) -> str:
    return f"\x1b]{body}{ST}"


def progress(state: Progress, percent: int = 0) -> str:
    return osc(f"9;4;{STATES[state]};{max(0, min(100, percent))}")


def notification(kind: Notify, key: str, title: str, body: str) -> str:
    """key: a second message with the same key replaces the first one, if the terminal can do this."""
    title, body = safe(title)[:MAX_NOTE].strip(), safe(body)[:MAX_NOTE].strip()
    match kind:
        case "99":
            name = re.sub(r"[^A-Za-z0-9_.+-]", "-", key)[:64] or "unop"
            return osc(f"99;i={name}:o=unfocused:d=0:p=title;{title}") + osc(f"99;i={name}:o=unfocused:d=1:p=body;{body}")
        case "777":
            return osc(f"777;notify;{title.replace(';', ',')};{body.replace(';', ',')}")
        case "9":
            return osc(f"9;{f'{title}: {body}'.lstrip('0123456789; ')}")  # "9;4;..." is a progress code, not a message
    return ""


def link(address: str) -> str:
    """The start of a link. Empty: this address cannot be a link."""
    try:
        parts = urlsplit("".join(char for char in address if char.isprintable()))
        if parts.scheme not in ("http", "https", "file") or not (parts.netloc or parts.scheme == "file" and parts.path.startswith("/")):
            return ""
    except ValueError:
        return ""
    return osc("8;;" + quote(parts.geturl(), safe="!#$%&'()*+,/:;=?@[]~"))


def file_url(path: str, remote: bool) -> str:
    """remote: the terminal is on a different computer. The name of this computer stops it from opening a file of its own."""
    found = Path(path)
    if not found.is_absolute():
        return ""
    return found.as_uri().replace("file://", f"file://{socket.gethostname()}", 1) if remote else found.as_uri()


def zone(title: str, body: str, code: int = 0) -> str:
    """The terminal can jump to this output and select it."""
    return f"{osc('133;A')}{safe(title)}\n{osc('133;C')}{body}\n{osc(f'133;D;{code}')}"


def copy(text: str) -> str:
    """Empty: the text is too long. A part of a command is worse than no command."""
    data = safe(text).encode("utf-8", "replace")
    return osc(f"52;c;{base64.b64encode(data).decode()}") if len(data) <= MAX_COPY else ""


def image(png: bytes, columns: int, rows: int, number: int = 0) -> str:
    """The Kitty graphics protocol. number: for an image that remove() deletes. The cursor then stays at its position."""
    text = base64.b64encode(png).decode()
    parts = [text[start:start + CHUNK] for start in range(0, len(text), CHUNK)] or [""]
    head = f"a=T,f=100,q=2,c={columns},r={rows}," + (f"i={number},C=1," if number else "")
    return "".join(f"\x1b_G{head if index == 0 else ''}m={int(index < len(parts) - 1)};{part}{ST}" for index, part in enumerate(parts))


def remove(number: int) -> str:
    return f"\x1b_Ga=d,d=I,i={number},q=2{ST}"


def reset(features: Features, number: int) -> str:
    """Stop each mode. The first ST ends a code that a signal cut."""
    if not features:
        return ""
    return (ST + (SYNC_OFF if features.sync else "") + (LINK_OFF if features.links else "") + (progress("clear") if features.progress else "")
            + (remove(number) if features.graphics else "") + (KEYS_OFF if features.keyboard else ""))


_KEY = re.compile(r"\x1b\[(\d+)(?::\d*)?(?::(\d+))?(?:;(\d+)(?::\d+)?)?(?:;[\d:]*)?u")
_LOCKS = 64 | 128  # Caps Lock and Num Lock


def key(code: str) -> str:
    """The usual text of a key that the Kitty keyboard protocol reports. Empty: this program does not use the key."""
    if found := re.fullmatch(r"\x1b\[1;(\d+)([A-D])", code):  # an arrow, for example with Num Lock
        return f"\x1b[{found[2]}" if (int(found[1]) - 1) & ~_LOCKS == 0 else ""
    if not (found := _KEY.fullmatch(code)):
        return code
    number, held = int(found[1]), (int(found[3] or 1) - 1) & ~_LOCKS
    if held == 4:  # Ctrl
        number = int(found[2] or number)
        return chr(number & 0x1F) if 97 <= number <= 122 else ""
    return {27: "\x1b", 13: "\r", 9: "\t", 127: "\x7f", 57414: "\r"}.get(number, "") if held == 0 else ""


def split(env: Mapping[str, str], kitten: str | None, folder: Path, command: list[str]) -> list[str] | None:
    """The command that starts a second pane. None: this is not Kitty, or its remote control has no socket.

    Without a socket, kitten reads the answer from the terminal, where this program reads the keys.
    """
    if not (kitten and env.get("KITTY_WINDOW_ID") and env.get("KITTY_LISTEN_ON")):
        return None
    return [kitten, "@", "launch", "--location=vsplit", "--keep-focus", "--hold", f"--cwd={folder}", *command]
