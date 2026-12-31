"""V01_CONTRACT.md section 3.8: the formats of agent folders."""

import hashlib
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from unop import folder as core
from unop.contracts import AgentFolder, FolderError, Json
from unop.folder import catalog, read_skill, rules_for
from unop.hooks import Hook, Result, from_folder, matches, run
from unop_agentdir import FolderReader, prepare, render_command


read = FolderReader().read


def put(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def claude(root: Path, files: dict[str, str]) -> AgentFolder:
    return read(put(root, {".claude/" + name: text for name, text in files.items()}), [".claude"])


def test_default_folder(tmp_path: Path) -> None:
    put(tmp_path, {"AGENTS.md": "x", ".claude/rules/a.md": "x"})
    empty = core.read(tmp_path, None)
    assert not any(empty)  # .claude is not read without a selector
    put(tmp_path, {".agents/rules/b.md": "b"})
    folder = core.read(tmp_path, None)
    assert folder.instructions == ("x",) and [rule.name for rule in folder.rules] == ["b"]


@pytest.mark.parametrize("name", ["absent", "..", ".", "../other", "/etc", "a/../.."])
def test_wrong_folder(tmp_path: Path, name: str) -> None:
    (tmp_path / "work/a").mkdir(parents=True)
    (tmp_path / "other").mkdir()
    with pytest.raises(FolderError):
        read(tmp_path / "work", [name])


def test_instructions_order_and_priority(tmp_path: Path) -> None:
    put(tmp_path, {"AGENTS.md": "root", "CLAUDE.md": "no", ".claude/CLAUDE.md": "inner @docs/a.md `@b/c.md`", ".codex/AGENTS.md": "codex"})
    folder = read(tmp_path, [".claude", ".codex"])
    assert folder.instructions == ("root", "inner @docs/a.md `@b/c.md`", "codex")
    assert "CLAUDE.md: AGENTS.md has priority" in folder.unused
    assert [line for line in folder.unused if "import" in line] == [".claude/CLAUDE.md: unop does not import @docs/a.md"]


def test_files_have_the_digest_of_each_file_that_is_read(tmp_path: Path) -> None:
    folder = claude(tmp_path, {"skills/a/SKILL.md": "---\ndescription: d\n---\nbody", "skills/a/scripts/x.sh": "echo",
                               "rules/r.md": "r", "hooks/guard.sh": "exit 2", "settings.json": "{}", "notes.txt": "n"})
    assert set(folder.files) == {f".claude/{name}" for name in (
        "skills/a/SKILL.md", "skills/a/scripts/x.sh", "rules/r.md", "hooks/guard.sh", "settings.json")}
    assert folder.files[".claude/rules/r.md"] == hashlib.sha256(b"r").hexdigest()
    assert ".claude/notes.txt: unop does not read it" in folder.unused


def test_rules_with_paths(tmp_path: Path) -> None:
    folder = claude(tmp_path, {
        "rules/all.md": "ALL", "rules/web/ts.md": '---\npaths:\n  - "src/**/*.{ts,tsx}"\n  - ./lib/*.js\n---\nTS',
        "rules/one.md": "---\npaths: docs/**, *.md\n---\nDOC", "rules/default.rules": "prefix_rule()"})
    assert rules_for(folder, []) == ["ALL"]
    for file in ("src/a.ts", "src/x/y/a.tsx", "./lib/a.js"):
        assert rules_for(folder, [file]) == ["ALL", "TS"]
    for file in ("src/a.tsz", "lib/x/a.js", "xsrc/a.ts"):
        assert rules_for(folder, [file]) == ["ALL"]
    assert rules_for(folder, ["docs/a/b.txt"]) == rules_for(folder, ["README.md"]) == rules_for(folder, ["a/b.md"]) == ["ALL", "DOC"]
    assert ".claude/rules/default.rules: unop does not read Starlark rules" in folder.unused


@pytest.mark.parametrize("pattern, yes, no", [
    ("/*.md", "a.md", "x/a.md"), ("*.md", "x/a.md", "a.mdx"), ("a/[bc]?.ts", "a/bz.ts", "a/dz.ts"), ("[!a].x", "b.x", "a.x"),
    ("a.b/*", "a.b/c", "aXb/c"), ("src/**/*", "src/a/b", "src2/a"), ("{a", "{a", "a"), ("x/{a,b}/*.{c,d}", "x/b/z.d", "x/b/z.e")])
def test_path_glob(tmp_path: Path, pattern: str, yes: str, no: str) -> None:
    folder = claude(tmp_path, {"rules/a.md": f"---\npaths:\n  - '{pattern}'\n---\nR"})
    assert rules_for(folder, [yes]) == ["R"] and rules_for(folder, [no]) == []


def test_skills(tmp_path: Path) -> None:
    folder = claude(tmp_path, {
        "skills/pdf/SKILL.md": "---\nname: pdf\ndescription: >\n  Read: a PDF.\n  Use it for forms.\nallowed-tools: Bash\n---\n# PDF",
        "skills/pdf/ref/forms.md": "FORMS", "skills/hidden/SKILL.md": "---\ndescription: h\ndisable-model-invocation: true\n---\nH",
        "skills/mute/SKILL.md": "text", "skills/group/deep/SKILL.md": "x", "secret.txt": "S"})
    assert catalog(folder) == "- pdf: Read: a PDF. Use it for forms."
    assert read_skill(folder, "pdf", None) == "# PDF" and read_skill(folder, "pdf", "ref/forms.md") == "FORMS"
    assert folder.skills["hidden"].body == "H" and folder.skills["mute"].body == "text"
    for name, file in [("hidden", None), ("mute", None), ("no", None), ("pdf", "../../secret.txt"), ("pdf", "/etc/hosts"),
                       ("pdf", "ref"), ("pdf", "no.md")]:
        with pytest.raises(FolderError):
            read_skill(folder, name, file)
    assert ".claude/skills/pdf/SKILL.md: no effect: allowed-tools" in folder.unused
    assert any("group/deep/SKILL.md" in line for line in folder.unused)
    (tmp_path / ".claude/skills/pdf/ref/forms.md").write_text("CHANGED")
    with pytest.raises(FolderError, match="changed"):
        read_skill(folder, "pdf", "ref/forms.md")
    (tmp_path / ".claude/skills/pdf/new.md").symlink_to(tmp_path / ".claude/secret.txt")
    with pytest.raises(FolderError):
        read_skill(folder, "pdf", "new.md")


@pytest.mark.parametrize("link, target", [
    ("rules/a.md", "outside.md"), ("skills/s/x.md", "outside.md"), ("skills/s/x.md", ".claude/rules/in.md"), ("rules/d", "dir"),
    ("skills", "dir"), ("rules/a.md", "absent.md"), ("settings.json", "outside.md")])
def test_links_are_refused(tmp_path: Path, link: str, target: str) -> None:
    put(tmp_path, {"outside.md": "{}", "dir/a.md": "x", ".claude/rules/in.md": "in"})
    if link.startswith("skills/"):
        put(tmp_path, {".claude/skills/s/SKILL.md": "s"})
    (tmp_path / ".claude" / link).symlink_to(tmp_path / target)
    with pytest.raises(FolderError):
        read(tmp_path, [".claude"])


def test_link_in_the_folder_is_permitted(tmp_path: Path) -> None:
    put(tmp_path, {"AGENTS.md": "a", ".claude/rules/in.md": "in"})
    (tmp_path / ".claude/rules/b.md").symlink_to("in.md")
    (tmp_path / "real").mkdir()
    (tmp_path.parent / "away").mkdir(exist_ok=True)
    (tmp_path / "away").symlink_to(tmp_path.parent / "away")
    assert len(read(tmp_path, [".claude"]).rules) == 2
    with pytest.raises(FolderError):
        read(tmp_path, ["away"])


@pytest.mark.parametrize("header, tools", [
    ("", None), ("tools: Read, Bash(git a, b), 'x'", ("Read", "Bash(git a, b)", "'x'")), ("tools: [Read, \"a b\"]", ("Read", "a b")),
    ("tools:\n  - Read\n  - Grep # why", ("Read", "Grep")), ("tools:\n- Read", ("Read",)), ("tools:", ()), ("tools: []", ()),
    ("tools: [Read,\n  Grep]", ("Read", "Grep")), ("tools: Read, Write\ndisallowedTools: Write(x)", ("Read",)),
    ("disallowedTools: Write", ()), ("permissions:\n  - action: edit\n    effect: deny", ()), ("allowed-tools: Read", ()),
    ("tools: Read\ndisallowedTools:\n  a: b", ())])
def test_agent_tools(tmp_path: Path, header: str, tools: tuple[str, ...] | None) -> None:
    folder = claude(tmp_path, {"agents/r.md": f"---\ndescription: d\n{header}\n---\nBODY"})
    assert folder.agents["r"].tools == tools and folder.agents["r"].body == "BODY"


@pytest.mark.parametrize("header", [
    "tools:\n  write: false", "tools: {write: false}", "tools: [Read", "tools: *all", "Tools: Read", '"tools": Read', " tools: Read",
    "description: d\n  tools: Read", "tools : Read", "tools: Read\ntools: Write", 'tools: "Read', "model:\n  a: b"])
def test_unreadable_restriction_is_an_error(tmp_path: Path, header: str) -> None:
    with pytest.raises(FolderError):
        claude(tmp_path, {"agents/r.md": f"---\n{header}\n---\nBODY"})


def test_agent_fields(tmp_path: Path) -> None:
    put(tmp_path, {
        ".claude/agents/a.md": "\ufeff---\r\nname: reviewer\r\ndescription: 'It''s: ok' # c\r\nmodel: inherit\r\ncolor: red\r\n---\r\nBODY",
        ".claude/agents/team/b.md": "PLAIN",
        ".codex/agents/x.toml": 'name = "reviewer"\ndescription = "toml"\ndeveloper_instructions = "DEV"\nmodel = "m"\nsandbox_mode = "read-only"'})
    first = read(tmp_path, [".claude"])
    assert first.agents["reviewer"] == ("reviewer", "It's: ok", "BODY", None, None) and first.agents["team/b"].body == "PLAIN"
    assert ".claude/agents/a.md: no effect: color" in first.unused
    both = read(tmp_path, [".claude", ".codex"])
    assert both.agents["reviewer"] == ("reviewer", "toml", "DEV", None, "m")  # the later folder wins
    assert ".codex/agents/x.toml: no effect: sandbox_mode" in both.unused


@pytest.mark.parametrize("files", [
    {"agents/a.toml": 'name = "a"'}, {"agents/a.toml": "="}, {"agents/a.md": "a", "agents/a.toml": 'developer_instructions = "x"'},
    {"agents/a.md": "---\ntools: Read"}, {"commands/a.md": "a", "prompts/a.md": "b"}, {"settings.json": "{"}, {"settings.json": "[]"},
    {"rules/a.md": "---\npaths: '[z-a]'\n---"}, {".mcp.json": "{}"}, {".mcp.json": '{"mcpServers": {"a__b": {}}}'}])
def test_broken_files_are_errors(tmp_path: Path, files: dict[str, str]) -> None:
    with pytest.raises(FolderError):
        claude(tmp_path, files)


def test_unreadable_line_is_reported(tmp_path: Path) -> None:
    folder = claude(tmp_path, {"rules/a.md": "---\n??? \npaths:\n  x: y\n---\nR"})
    assert folder.rules[0].paths == () and len(folder.unused) == 2


def test_commands(tmp_path: Path) -> None:
    folder = claude(tmp_path, {"commands/git/fix.md": "---\ndescription: d\nmodel: m\n---\nFix $1 in $2: $ARGUMENTS", "prompts/p.md": "P"})
    assert set(folder.commands) == {"git:fix", "p"}
    assert ".claude/commands/git/fix.md: no effect: model" in folder.unused
    assert folder.commands["git:fix"]('"a b" $1') == 'Fix a b in $1: "a b" $1'
    assert render_command("Do it.", "now") == "Do it.\n\nnow" and render_command("Do it.", "") == "Do it."
    assert render_command(r"\$1 $1 $2 $10", "it's") == "$1 it's  $10"
    assert render_command("KEY=!`x` $1", "!`id`") == "KEY=!`x` !`id`"


@pytest.mark.parametrize("text", ["!`id`", "a !`id`", "x\n!`id`", "```!\nid\n```", "$0", "$ARGUMENTS[1]"])
def test_command_is_refused(text: str) -> None:
    with pytest.raises(FolderError):
        render_command(text, "a")


def hooks(event: str, handler: dict[str, object], matcher: str | None = None) -> str:
    group = {"hooks": [{"type": "command", "command": "./x.sh"} | handler]} | ({"matcher": matcher} if matcher is not None else {})
    return json.dumps({"hooks": {event: [group]}})


def test_hooks(tmp_path: Path) -> None:
    folder = claude(tmp_path, {
        "settings.json": hooks("PreToolUse", {"timeout": 1.5, "args": ["-v"]}, "Edit|Write"), "hooks.json": hooks("PostToolUse", {}, "Bash"),
        "hooks/hooks.json": hooks("Stop", {"if": "Bash(rm *)"}, "ignored")})
    assert list(folder.hooks) == [
        ("call.before", r"\A(?:Edit|Write)\Z", ["./x.sh", "-v"], 2, ".claude/settings.json", prepare),
        ("call.after", "(?s:.*)(?:Bash)(?s:.*)", "./x.sh", 600, ".claude/hooks.json", prepare),
        ("agent.after", None, "./x.sh", 600, ".claude/hooks/hooks.json", prepare)]
    assert any("no effect: if" in line for line in folder.unused)


@pytest.mark.parametrize("matcher, yes, no", [
    ("*", ["x"], []), ("", ["x"], []), ("Bash", ["Bash"], ["BashOutput", "bash"]), ("Edit, Write", ["Edit", "Write"], ["Edit, Write"]),
    ("^Notebook", ["NotebookEdit"], ["xNotebook"]), ("Edit.*", ["NotebookEdit"], ["Read"]), ("mcp__m__.*", ["mcp__m__a"], ["mcp__n__a"]),
    ("^(a|b)$", ["a"], ["ab"])])
def test_matcher(tmp_path: Path, matcher: str, yes: list[str], no: list[str]) -> None:
    pattern = claude(tmp_path, {"settings.json": hooks("PreToolUse", {}, matcher)}).hooks[0].tools
    for test in (re.search, re.fullmatch, re.match):
        assert all(pattern is None or test(pattern, name) for name in yes) and not any(test(pattern, name) for name in no)


@pytest.mark.parametrize("text, count", [
    (hooks("PreCompact", {}), 0), (hooks("PreToolUse", {"type": "prompt"}), 0), (hooks("PreToolUse", {"shell": "powershell"}), 0),
    (hooks("SessionStart", {}, "compact"), 0), (hooks("SessionStart", {}, "startup|resume"), 1),
    ('{"disableAllHooks": true, ' + hooks("Stop", {})[1:], 0), ('{"permissions": {"deny": ["x"]}}', 0)])
def test_hooks_that_core_cannot_use_are_reported(tmp_path: Path, text: str, count: int) -> None:
    folder = claude(tmp_path, {"settings.json": text})
    assert len(folder.hooks) == count and len(folder.unused) == 1 - count


@pytest.mark.parametrize("text", [
    hooks("PreToolUse", {}, "("), hooks("PreToolUse", {"timeout": 0}), hooks("PreToolUse", {"timeout": "9"}), hooks("PreToolUse", {"command": 3}),
    hooks("PreToolUse", {"args": "x"}), '{"hooks": {"PreToolUse": [{}]}}', '{"hooks": {"PreToolUse": 3}}', '{"hooks": []}'])
def test_broken_hook_is_an_error(tmp_path: Path, text: str) -> None:
    with pytest.raises(FolderError):
        claude(tmp_path, {"settings.json": text})


def test_mcp_servers(tmp_path: Path) -> None:
    put(tmp_path, {".mcp.json": '{"mcpServers": {"a": {"command": "x"}, "b": {"url": "u"}}}',
                   ".claude/.mcp.json": '{"mcpServers": {"a": {"command": "y", "env": {"T": "${T}"}}}}'})
    folder = read(tmp_path, [".claude"])
    assert folder.mcp == {"a": {"command": "y", "env": {"T": "${T}"}}, "b": {"url": "u"}}
    assert set(folder.files) == {".mcp.json", ".claude/.mcp.json"}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no FIFO files")
def test_fifo_does_not_block(tmp_path: Path) -> None:
    (tmp_path / ".claude/rules").mkdir(parents=True)
    os.mkfifo(tmp_path / ".claude/rules/a.md")
    assert read(tmp_path, [".claude"]).unused == (".claude/rules/a.md: not a regular file",)


# A hook of a folder, in core.

EVENT: dict[str, Json] = {"event": "call.before", "workflow": "w", "run_id": "r1", "step": "s", "subject": "poke",
                          "data": {"args": {"x": 1}, "call_id": "c1", "result": "done", "prompt": "hi", "output": "bye"}}
NAMES = {"call.before": "PreToolUse", "call.after": "PostToolUse", "agent.before": "UserPromptSubmit", "agent.after": "Stop",
         "run.start": "SessionStart", "run.end": "SessionEnd"}


def folder_hook(root: Path, handler: dict[str, object], on: str = "call.before", matcher: str | None = None) -> Hook:
    [found] = from_folder(claude(root, {"settings.json": hooks(NAMES[on], handler, matcher)}).hooks)
    return found


def go(hook: Hook, root: Path) -> Result:
    return asyncio.run(run(hook, EVENT | {"event": hook.on}, root=root, ask=None))


@pytest.mark.parametrize("pattern, tool, expected", [
    (None, None, True), ("", "poke", True), ("*", None, True), ("poke", "poke", True), ("poke", "poker", False),
    ("peek|poke", "poke", True), ("peek, poke", "poke", True), ("mcp__a", "mcp__a__b", False),
    ("mcp__a__.*", "mcp__a__b", True), ("^po", "poke", True), ("poke", None, False), (".*", None, False)])
def test_matcher_in_core(tmp_path: Path, pattern: str | None, tool: str | None, expected: bool) -> None:
    assert matches(folder_hook(tmp_path, {}, matcher=pattern), "call.before", "subject", tool) is expected


@pytest.mark.parametrize("on, expected", [
    ("call.before", {"hook_event_name": "PreToolUse", "tool_name": "poke", "tool_input": {"x": 1}, "tool_use_id": "c1"}),
    ("call.after", {"hook_event_name": "PostToolUse", "tool_response": "done"}),
    ("agent.before", {"hook_event_name": "UserPromptSubmit", "prompt": "hi"}),
    ("agent.after", {"hook_event_name": "Stop", "last_assistant_message": "bye", "stop_hook_active": False}),
    ("run.start", {"hook_event_name": "SessionStart", "source": "startup"}),
    ("run.end", {"hook_event_name": "SessionEnd", "reason": "other"})])
def test_input_of_the_format(tmp_path: Path, on: str, expected: Any) -> None:
    assert go(folder_hook(tmp_path, {"command": 'cat > "$CLAUDE_PROJECT_DIR"/in.json'}, on), tmp_path).decision == "allow"
    found = json.loads((tmp_path / "in.json").read_text())
    assert found | expected == found
    assert found["session_id"] == "r1" and found["cwd"] == str(tmp_path)


def test_the_directory_in_a_list_of_words(tmp_path: Path) -> None:
    assert go(folder_hook(tmp_path, {"command": "/bin/sh", "args": ["-c", "touch ${CLAUDE_PROJECT_DIR}/made"]}), tmp_path) == Result("allow")
    assert (tmp_path / "made").exists()


@pytest.mark.parametrize("answer, denied", [
    ({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}, True),
    ({"decision": "block", "reason": "no"}, True), ({"continue": False, "stopReason": "no"}, True),
    ({"hookSpecificOutput": {"permissionDecision": "ask"}}, False), ({"decision": "approve"}, False),
    ({"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"x": 2}}}, False)])
def test_decision_of_the_format(tmp_path: Path, answer: Any, denied: bool) -> None:
    result = go(folder_hook(tmp_path, {"command": "/bin/echo", "args": [json.dumps(answer)]}), tmp_path)
    assert result == (Result("deny", ".claude/settings.json: no") if denied else Result("allow"))
