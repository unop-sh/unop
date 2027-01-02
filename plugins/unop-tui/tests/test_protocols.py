"""The detection of the terminal, and each code with hostile text."""

import base64
import re
from pathlib import Path
from typing import Any

import pytest
from unop_tui import protocols
from unop_tui.protocols import PLAIN, TERMINALS, Features, detect
from unop_tui.screen import cells, line

EVIL = "\x1b]0;x\x07\x1b\\\x9c\x9d52;c;eA==\x9c\r\n\x00evil;4;1\u202e\ud800"
CODE = re.compile(r"\x1b(?:\][^\x00-\x1f\x7f-\x9f]*|_G[^\x00-\x1f\x7f-\x9f]*)\x1b\\")


@pytest.mark.parametrize("env, name", [
    ({"TERM": "xterm-ghostty"}, "ghostty"), ({"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty"}, "ghostty"),
    ({"TERM": "xterm-256color", "GHOSTTY_RESOURCES_DIR": "/x"}, "ghostty"),
    ({"TERM": "xterm-kitty"}, "kitty"), ({"TERM": "xterm-256color", "KITTY_WINDOW_ID": "1"}, "kitty"),
    ({"TERM": "xterm-256color", "TERM_PROGRAM": "WezTerm"}, "wezterm"), ({"TERM": "xterm-256color", "TERM_PROGRAM": "iTerm.app"}, "iterm2"),
    ({"TERM": "xterm-256color", "TERM_PROGRAM": "Tabby"}, "tabby"), ({"TERM": "xterm-256color", "WT_SESSION": "x"}, "windows-terminal"),
    ({"TERM": "xterm-256color", "TERM_PROGRAM": "vscode"}, "vscode"), ({"TERM": "xterm-256color"}, "xterm"), ({"TERM": "xterm-256color", "TERM_PROGRAM": "Apple_Terminal"}, "xterm"),
    # variables that a different terminal left
    ({"TERM": "xterm-kitty", "TERM_PROGRAM": "iTerm.app"}, "kitty"), ({"TERM": "xterm-256color", "TERM_PROGRAM": "vscode", "KITTY_WINDOW_ID": "1"}, "vscode"),
    ({"TERM": "tmux-256color", "KITTY_WINDOW_ID": "1"}, "multiplexer"), ({"TERM": "xterm-kitty", "TMUX": "x"}, "multiplexer"),
    ({"TERM": "dumb"}, "plain"), ({"TERM": "linux"}, "plain"), ({}, "plain"), ({"TERM": "xterm-kitty", "UNOP_TERM": "plain"}, "plain"),
])
def test_detection(env: dict[str, str], name: str) -> None:
    assert detect(env, True) == TERMINALS.get(name, PLAIN) and detect(env, True).name == name
    assert detect(env | {"UNOP_TERM": "full"}, False) == PLAIN  # a pipe gets no code, also if the person forces them


def test_the_override() -> None:
    full = detect({"TERM": "vt220", "UNOP_TERM": "full"}, True)
    assert full.graphics and full.keyboard and full.notify == "9" and detect({"TERM": "xterm-kitty", "UNOP_TERM": "full"}, True).notify == "99"
    with pytest.raises(ValueError, match="UNOP_TERM"):
        detect({"TERM": "xterm", "UNOP_TERM": "loud"}, True)
    assert {name for name, found in TERMINALS.items() if found.graphics} == {"ghostty", "kitty", "wezterm"}


@pytest.mark.parametrize("make", [
    *(lambda text, kind=kind: protocols.notification(kind, text, text, text) for kind in ("9", "99", "777")),
    lambda text: protocols.link("https://example.com/" + text), lambda text: protocols.copy(text), lambda text: protocols.zone(text, "").replace("\n", ""),
    lambda text: protocols.file_url("/tmp/" + text.replace("\x00", "").replace("\ud800", ""), True) and protocols.link("file:///tmp/" + text),
    lambda text: line(cells(text, "", "https://example.com/" + text), False, links=True),
])
def test_text_cannot_leave_its_code(make: Any) -> None:
    out = make(EVIL)
    assert out and CODE.search(out) and not re.search(r"[\x00-\x1f\x7f-\x9f\u202e\ud800]", CODE.sub("", out))


def test_each_notification() -> None:
    assert protocols.notification("777", "k", "a;b", "c;d") == "\x1b]777;notify;a,b;c,d\x1b\\"
    assert protocols.notification("9", "k", "4;1;50", "x") == "\x1b]9;: x\x1b\\"  # never a progress code
    assert protocols.notification("99", "a/b:c", "t", "b") == "\x1b]99;i=a-b-c:o=unfocused:d=0:p=title;t\x1b\\\x1b]99;i=a-b-c:o=unfocused:d=1:p=body;b\x1b\\"
    assert protocols.notification("", "k", "t", "b") == "" and len(protocols.notification("9", "k", "t" * 9999, "b" * 9999)) < 500


def test_progress_links_and_zones() -> None:
    assert [protocols.progress(state, 250) for state in ("clear", "normal", "error", "busy", "paused")] == [f"\x1b]9;4;{number};100\x1b\\" for number in range(5)]  # type: ignore[arg-type]
    for bad in ("javascript:alert(1)", "data:x", "ssh://host", "http://", "file:relative", "", "http://[x", "\x1b]8;;"):
        assert protocols.link(bad) == ""
    assert protocols.link("https://example.com/ä b?c=1") == "\x1b]8;;https://example.com/%C3%A4%20b?c=1\x1b\\"
    assert protocols.file_url("/a b/c.py", False) == "file:///a%20b/c.py" and protocols.file_url("c.py", False) == ""
    assert re.fullmatch(r"file://[^/]+/a", protocols.file_url("/a", True))
    assert protocols.zone("t", "b", 1) == "\x1b]133;A\x1b\\t\n\x1b]133;C\x1b\\b\n\x1b]133;D;1\x1b\\"
    assert line(cells("run", "", "https://example.com"), False) == "run"


def test_the_clipboard() -> None:
    found = re.fullmatch(r"\x1b\]52;c;(.*)\x1b\\", protocols.copy("unop rollback x\nrm -rf /"))
    assert found and base64.b64decode(found[1]) == b"unop rollback x rm -rf /"  # a pasted line break would start a command
    assert protocols.copy("x" * protocols.MAX_COPY) and protocols.copy("x" * (protocols.MAX_COPY + 1)) == ""


def test_the_image_is_in_chunks() -> None:
    data = bytes(range(256)) * 40
    parts = re.findall(r"\x1b_G([^;]*);([^\x1b]*)\x1b\\", protocols.image(data, 10, 5, 3))
    assert parts[0][0] == "a=T,f=100,q=2,c=10,r=5,i=3,C=1,m=1" and [head for head, _ in parts[1:]] == ["m=1"] * (len(parts) - 2) + ["m=0"]
    assert all(len(text) <= 4096 for _, text in parts) and base64.b64decode("".join(text for _, text in parts)) == data
    assert protocols.image(b"x", 1, 1) == "\x1b_Ga=T,f=100,q=2,c=1,r=1,m=0;eA==\x1b\\"


@pytest.mark.parametrize("code, key", [("\x1b[27u", "\x1b"), ("\x1b[27;129u", "\x1b"), ("\x1b[99;5u", "\x03"), ("\x1b[1089::99;5u", "\x03"), ("\x1b[99;69u", "\x03"), ("\x1b[57414u", "\r"),
                                       ("\x1b[1;129A", "\x1b[A"), ("\x1b[1;5A", ""), ("\x1b[121;3u", ""), ("a", "a"), ("\x1b[A", "\x1b[A"), ("\x1b[200~y\x1b[201~", "\x1b[200~y\x1b[201~")])
def test_keys(code: str, key: str) -> None:
    assert protocols.key(code) == key


def test_the_reset_has_each_mode() -> None:
    assert protocols.reset(PLAIN, 1) == "" and protocols.reset(Features("x", links=True), 1) == "\x1b\\\x1b]8;;\x1b\\"
    for features in TERMINALS.values():
        out = protocols.reset(features, 1)
        assert ("\x1b[<u" in out, "9;4;0" in out, "a=d" in out) == (features.keyboard, features.progress, features.graphics)


def test_the_second_pane_needs_kitty_with_a_socket() -> None:
    env = {"KITTY_WINDOW_ID": "1", "KITTY_LISTEN_ON": "unix:/x"}
    assert protocols.split(env, "/bin/kitten", Path("/w"), ["unop", "logs"]) == ["/bin/kitten", "@", "launch", "--location=vsplit", "--keep-focus", "--hold", "--cwd=/w", "unop", "logs"]
    assert protocols.split(env, None, Path(), []) is None
    assert all(protocols.split({key: value for key, value in env.items() if key != name}, "k", Path(), []) is None for name in env)
