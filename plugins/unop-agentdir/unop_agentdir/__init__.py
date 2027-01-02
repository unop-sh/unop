"""folder:agentdir: the open formats in .agents, .claude, .codex, and .opencode.

This module only reads files. It never executes their content. A restriction that it cannot read is an error,
because to ignore it would add authority. Each other item that unop cannot use gives a sentence in AgentFolder.unused.
"""

import hashlib
import json
import math
import posixpath
import re
import shlex
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from unop.contracts import AgentDef, AgentFolder, FolderError, FolderHook, Json, Rule, Skill

HOOK_TIMEOUT_S = 600  # the default of both formats
EVENTS = {"PreToolUse": "call.before", "PostToolUse": "call.after", "UserPromptSubmit": "agent.before",
          "Stop": "agent.after", "SessionStart": "run.start", "SessionEnd": "run.end"}
SOURCES = {"SessionStart": "startup", "SessionEnd": "other"}  # the matcher of these events tests this value
RESTRICTIONS = ("disallowedTools", "allowed-tools", "permissions", "permission", "features")
KNOWN = ("AGENTS.md", "CLAUDE.md", "rules", "skills", "agents", "commands", "prompts", "settings.json", "hooks.json",
         "hooks", ".mcp.json", ".gitignore", ".DS_Store")
SHELL = re.compile(r"(?m)(?:^|(?<=\s))!`|^\s*```!")


# Frontmatter.

def _scalar(text: str) -> str | None:
    """Return a YAML scalar as text. None: unop cannot read it."""
    if text[:1] == '"':
        match = re.fullmatch(r'("(?:[^"\\]|\\.)*")\s*(?:#.*)?', text)
        try:
            return str(json.loads(match[1])) if match else None
        except ValueError:
            return None
    if text[:1] == "'":
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", text)
        return match[1].replace("''", "'") if match else None
    if text[:1] in tuple("[]{}&*!|>%@`"):
        return None
    return re.sub(r"(?:^|\s)#.*", "", text).strip()


def _split(text: str) -> list[str]:
    """Split at the commas that are not in brackets, braces, or quotes."""
    parts = re.findall(r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|\([^)]*\)|\{[^}]*\}|[^,])+""", text)
    return [part.strip() for part in parts if part.strip()]


def _list(items: Iterable[str]) -> list[str] | None:
    values = [_scalar(item) for item in items]
    return None if None in values else [value for value in values if value]


def _frontmatter(text: str, source: str) -> tuple[dict[str, Any], str, list[str]]:
    """Return the keys, the body, and the lines that unop cannot read. The value None is a value that unop cannot read.

    shortcut: the YAML subset of agent files. Nested tables, anchors, and inline tables are None.
    """
    lines = text.split("\n")
    if lines[0].rstrip() != "---":
        return {}, text, []
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
    if end is None:
        raise FolderError(f"{source}: the frontmatter has no end line ---")
    data: dict[str, Any] = {}
    bad: list[str] = []
    header = lines[1:end]
    i = 0
    while i < len(header):
        line, i = header[i], i + 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([\w./-]+):(?:\s+(.*))?", line.rstrip())
        if not match:
            bad.append(line.strip())
            continue
        key, value = match[1], (match[2] or "").strip()
        if key in data:
            raise FolderError(f"{source}: the frontmatter has {key} two times")
        block = []
        while i < len(header) and (not header[i].strip() or header[i][0] in " \t" or (
                not value and re.match(r"-(\s|$)", header[i]))):
            block.append(header[i])
            i += 1
        content = [item for item in block if item.strip() and not item.lstrip().startswith("#")]
        if re.fullmatch(r"[|>][+-]?", value):
            indent = min((len(item) - len(item.lstrip()) for item in block if item.strip()), default=0)
            data[key] = ("\n" if value[0] == "|" else " ").join(item[indent:].rstrip() for item in block).strip()
        elif not value and content:
            items = [re.fullmatch(r"\s*-\s+(.+)", item) for item in content]
            texts = [item[1].strip() for item in items if item]
            nested = len(texts) != len(items) or any(re.match(r"[\w./-]+:(\s|$)", item) for item in texts)
            data[key] = None if nested else _list(texts)
        elif value[:1] == "[":
            inline = re.fullmatch(r"\[(.*)\]\s*(?:#.*)?", " ".join([value, *map(str.strip, content)]))
            data[key] = _list(_split(inline[1])) if inline else None
        else:
            data[key] = _scalar(" ".join([value, *map(str.strip, content)]))
    return data, "\n".join(lines[end + 1:]).strip("\n"), bad


def _names(value: Any) -> list[str] | None:
    """A list, or one string with commas."""
    return _split(value) if isinstance(value, str) else value


# Loading.

class _Loader:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files: dict[str, str] = {}
        self.unused: list[str] = []
        self.instructions: list[str] = []
        self.rules: dict[str, Rule] = {}
        self.skills: dict[str, Skill] = {}
        self.agents: dict[str, AgentDef] = {}
        self.commands: dict[str, str] = {}
        self.hooks: list[FolderHook] = []
        self.mcp: dict[str, Mapping[str, Any]] = {}

    def name(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def read(self, path: Path, limit: Path) -> bytes:
        """Read a file one time. Its digest covers the bytes that unop uses."""
        if not path.resolve().is_relative_to(limit.resolve()):
            raise FolderError(f"{self.name(path)}: the link leaves {self.name(limit) if limit != self.root else 'the workflow directory'}")
        try:
            data = path.read_bytes()
        except OSError as error:
            raise FolderError(f"{self.name(path)}: {error.strerror}") from error
        self.files[self.name(path)] = hashlib.sha256(data).hexdigest()
        return data

    def text(self, path: Path, limit: Path) -> str:
        try:
            return self.read(path, limit).decode("utf-8-sig").replace("\r\n", "\n")
        except UnicodeDecodeError as error:
            raise FolderError(f"{self.name(path)}: not UTF-8 text") from error

    def json(self, path: Path, limit: Path) -> dict[str, Any]:
        try:
            data = json.loads(self.text(path, limit))
        except ValueError as error:
            raise FolderError(f"{self.name(path)}: {error}") from error
        if not isinstance(data, dict):
            raise FolderError(f"{self.name(path)}: not a JSON object")
        return data

    def markdown(self, path: Path, folder: Path, used: Sequence[str], text: Sequence[str] = ()) -> tuple[dict[str, Any], str, str]:
        """Return the frontmatter, the body, and the frontmatter text. Report each key and line without an effect. text: documentation keys."""
        source = self.name(path)
        raw = self.text(path, folder)
        data, body, bad = _frontmatter(raw, source)
        self.unused += [f"{source}: the frontmatter line {line!r} is not readable" for line in bad]
        self.unused += [f"{source}: the value of {key} is not readable" for key in used if key in data and data[key] is None]
        if other := [key for key in data if key not in used and key not in text]:
            self.unused.append(f"{source}: no effect: {', '.join(other)}")
        return data, body, raw.partition("\n---")[0] if raw.startswith("---") else ""

    def walk(self, directory: Path) -> Iterator[Path]:
        """Each file below the directory. A link to a directory is an error: unop would follow or ignore it silently."""
        if directory.is_symlink():
            raise FolderError(f"{self.name(directory)}: a link to a directory is not permitted")
        for path in sorted(directory.iterdir()):
            if path.is_dir():
                yield from self.walk(path)
            elif path.is_file():
                yield path
            elif path.is_symlink():
                raise FolderError(f"{self.name(path)}: the link has no target")
            else:
                self.unused.append(f"{self.name(path)}: not a regular file")

    def select(self, folder: Path, kind: str, *suffixes: str) -> Iterator[Path]:
        """Files of one kind. Report the others."""
        if not (folder / kind).is_dir():
            return
        for path in self.walk(folder / kind):
            if path.suffix in suffixes:
                yield path
            elif path.suffix == ".rules":
                self.unused.append(f"{self.name(path)}: unop does not read Starlark rules")
            elif path.name not in (".DS_Store", ".gitkeep"):
                self.unused.append(f"{self.name(path)}: unop does not read this file in {kind}")

    def folder(self, folder: Path) -> None:
        for path in sorted(folder.iterdir()):
            if path.name not in KNOWN:
                self.unused.append(f"{self.name(path)}: unop does not read it")
        for place in (folder.parent, folder):
            limit = folder if place == folder else self.root
            self._instructions(place, limit)
            if (place / ".mcp.json").is_file():
                self._mcp(place / ".mcp.json", limit)
        for path in self.select(folder, "rules", ".md"):
            self._rule(path, folder)
        self._skills(folder)
        agents: dict[str, AgentDef] = {}
        for path in self.select(folder, "agents", ".md", ".toml"):
            agent = (self._toml_agent if path.suffix == ".toml" else self._agent)(path, folder)
            if agent.name in agents:
                raise FolderError(f"{self.name(path)}: this folder has two agents {agent.name}")
            agents[agent.name] = agent
        self.agents |= agents
        commands: dict[str, str] = {}
        for kind in ("prompts", "commands"):
            for path in self.select(folder, kind, ".md"):
                name = ":".join(path.relative_to(folder / kind).with_suffix("").parts)
                if name in commands:
                    raise FolderError(f"{self.name(path)}: this folder has two commands {name}")
                commands[name] = self.markdown(path, folder, (), ("description", "argument-hint"))[1]
        self.commands |= commands
        for path in (folder / "settings.json", folder / "hooks.json"):
            if path.is_file():
                self._hooks(path, folder)
        for path in self.select(folder, "hooks", ".json", ".sh", ".py", ".js", ".ts"):
            if path == folder / "hooks/hooks.json":
                self._hooks(path, folder)
            else:
                self.read(path, folder)  # a script that a hook can start: a change needs a new acceptance

    def _instructions(self, place: Path, limit: Path) -> None:
        found = [place / name for name in ("AGENTS.md", "CLAUDE.md") if (place / name).is_file()]
        if not found or self.name(found[0]) in self.files:  # two folders can have the same parent
            return
        text = self.text(found[0], limit)
        self.instructions.append(text)
        self.unused += [f"{self.name(path)}: AGENTS.md has priority" for path in found[1:]]
        if (place / "CLAUDE.local.md").exists():
            self.unused.append(f"{self.name(place / 'CLAUDE.local.md')}: unop does not read personal files")
        plain = re.sub(r"(?s)```.*?```|`[^`\n]*`", "", text)
        self.unused += [f"{self.name(found[0])}: unop does not import @{path}"
                        for path in re.findall(r"(?:^|(?<=\s))@([\w~./-]*[./][\w/-]+)", plain)]

    def _rule(self, path: Path, folder: Path) -> None:
        data, body, _ = self.markdown(path, folder, ("paths",), ("description",))
        name = path.relative_to(folder / "rules").with_suffix("").as_posix()
        paths = tuple(_glob(pattern) for pattern in _names(data.get("paths")) or ())
        try:
            for pattern in paths:
                re.compile(pattern)
        except re.error as error:
            raise FolderError(f"{self.name(path)}: paths: {error}") from error
        self.rules[name] = Rule(name, body, paths)

    def _skills(self, folder: Path) -> None:
        if not (base := folder / "skills").is_dir():
            return
        paths = list(self.walk(base))
        roots = {path.parent for path in paths if path.name == "SKILL.md" and path.parent.parent == base}
        for path in paths:
            root = base / path.relative_to(base).parts[0]
            if root not in roots:
                if path.name != ".DS_Store":
                    self.unused.append(f"{self.name(path)}: not in a skills/<name>/SKILL.md directory")
            elif path != root / "SKILL.md":
                self.read(path, root)
        for root in sorted(roots):
            data, body, _ = self.markdown(root / "SKILL.md", root, ("name", "description", "disable-model-invocation"),
                                       ("license", "compatibility", "metadata", "argument-hint"))
            source, description = self.name(root / "SKILL.md"), data.get("description")
            if data.get("name") not in (None, root.name):
                self.unused.append(f"{source}: the skill name is the directory name {root.name}, not {data['name']}")
            hidden = "disable-model-invocation" in data and str(data["disable-model-invocation"]).lower() != "false"
            if hidden or not isinstance(description, str) or not description:
                self.unused.append(f"{source}: the agent cannot select this skill, because "
                                   f"{'disable-model-invocation is set' if hidden else 'it has no description'}")
                description = ""
            self.skills[root.name] = Skill(root.name, description, body, root)

    def _agent(self, path: Path, folder: Path) -> AgentDef:
        source = self.name(path)
        data, body, header = self.markdown(path, folder, ("name", "description", "tools", "model", *RESTRICTIONS))
        for key in re.findall(r"(?mi)^[ \t]*[\"']?([\w-]*tools|permissions?)[\"']?[ \t]*:", header):
            if key not in ("tools", *RESTRICTIONS) or key not in data:
                raise FolderError(f"{source}: the restriction {key} is not readable")
        tools = None
        if "tools" in data:
            tools = _names(data["tools"])
            if tools is None:
                raise FolderError(f"{source}: tools must be a list of names")
        return self._define(source, data, path.relative_to(folder / "agents").with_suffix("").as_posix(), body, tools)

    def _toml_agent(self, path: Path, folder: Path) -> AgentDef:
        source = self.name(path)
        try:
            data = tomllib.loads(self.text(path, folder))
        except tomllib.TOMLDecodeError as error:
            raise FolderError(f"{source}: {error}") from error
        body = data.get("developer_instructions")
        if not isinstance(body, str):
            raise FolderError(f"{source}: developer_instructions is missing")
        tools = data.get("tools")
        if tools is not None and not (isinstance(tools, list) and all(isinstance(tool, str) for tool in tools)):
            raise FolderError(f"{source}: tools must be a list of names")
        used = ("name", "description", "developer_instructions", "model", "tools", *RESTRICTIONS)
        if other := [key for key in data if key not in used]:
            self.unused.append(f"{source}: no effect: {', '.join(other)}")
        return self._define(source, data, path.stem, body, tools)

    def _define(self, source: str, data: Mapping[str, Any], name: str, body: str, tools: list[str] | None) -> AgentDef:
        denied = _names(data.get("disallowedTools"))
        if tools is not None and denied is not None:
            names = {tool.partition("(")[0].strip() for tool in denied}
            tools = [tool for tool in tools if tool.partition("(")[0].strip() not in names]
        if closed := [key for key in RESTRICTIONS if key in data and (key != "disallowedTools" or tools is None or denied is None)]:
            tools = []  # unop has no tool of this format to deny, thus it cannot apply the restriction in a narrower way
            self.unused.append(f"{source}: unop cannot apply {', '.join(closed)}. This agent gets no tools")
        for key in ("name", "model"):
            if key in data and (not isinstance(data[key], str) or not data[key]):
                raise FolderError(f"{source}: {key} must be text")
        model = data.get("model")
        description = data.get("description")
        return AgentDef(data.get("name", name), description if isinstance(description, str) else "", body,
                        None if tools is None else tuple(tools), None if model == "inherit" else model)

    def _mcp(self, path: Path, limit: Path) -> None:
        if (source := self.name(path)) in self.files:
            return
        data = self.json(path, limit)
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            raise FolderError(f"{source}: mcpServers is missing")
        for name, server in servers.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or "__" in name or not isinstance(server, dict):
                raise FolderError(f"{source}: the server {name!r} is not valid")
            self.mcp[name] = server

    def _hooks(self, path: Path, folder: Path) -> None:
        source = self.name(path)
        data = self.json(path, folder)
        if other := [key for key in data if key not in ("hooks", "$schema", "description", "disableAllHooks")]:
            self.unused.append(f"{source}: no effect: {', '.join(other)}")
        if data.get("disableAllHooks") is True:
            self.unused.append(f"{source}: disableAllHooks is set. The hooks of this file do not run")
            return
        events = data.get("hooks", {})
        if not isinstance(events, dict):
            raise FolderError(f"{source}: hooks must be an object")
        regex_only = path == folder / "hooks.json"  # Codex: a matcher is always a regular expression
        for event, groups in events.items():
            if event not in EVENTS:
                self.unused.append(f"{source}: unop has no event {event}")
                continue
            try:
                for group in groups:
                    pattern = _matcher(group.get("matcher"), regex_only)
                    if event in SOURCES and pattern and not re.search(pattern, SOURCES[event]):
                        self.unused.append(f"{source}: {event} with the matcher {group['matcher']!r} never occurs")
                        continue
                    for handler in group["hooks"]:
                        self._hook(source, event, pattern if event.endswith("ToolUse") else None, handler)
            except (AttributeError, KeyError, TypeError, ValueError, re.error) as error:
                raise FolderError(f"{source}: {event} is not valid: {error!r}") from error

    def _hook(self, source: str, event: str, pattern: str | None, handler: Mapping[str, Any]) -> None:
        if handler["type"] != "command" or handler.get("shell", "bash") != "bash":
            self.unused.append(f"{source}: {event}: unop does not run a {handler.get('shell') or handler['type']} hook")
            return
        command, timeout = handler["command"], handler.get("timeout", HOOK_TIMEOUT_S)
        if not isinstance(command, str) or not command:
            raise ValueError("command must be text")
        if isinstance(timeout, bool) or not timeout > 0:
            raise ValueError("timeout must be a positive number")
        if args := handler.get("args", []):
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                raise ValueError("args must be a list of text")
        if other := [key for key in handler if key not in ("type", "command", "args", "timeout", "shell", "statusMessage")]:
            self.unused.append(f"{source}: {event}: no effect: {', '.join(other)}. The hook runs each time, and unop waits for it")
        self.hooks.append(FolderHook(EVENTS[event], pattern, [command, *args] if "args" in handler else command, math.ceil(timeout), source, prepare))


def _matcher(matcher: str | None, regex_only: bool) -> str | None:
    """Return a Python pattern that gives the same result with search, match, and fullmatch."""
    if matcher in (None, "", "*"):
        return None
    assert matcher is not None
    if not regex_only and re.fullmatch(r"[\w\-, |]+", matcher, re.A):
        names = [re.escape(name.strip()) for name in re.split(r"[|,]", matcher) if name.strip()]
        return rf"\A(?:{'|'.join(names)})\Z"
    re.compile(matcher)
    return rf"(?s:.*)(?:{matcher})(?s:.*)"


def prepare(event: Mapping[str, Json], root: Path) -> tuple[Json, Mapping[str, str]]:
    """The stdin object of https://code.claude.com/docs/en/hooks. unop has no transcript, thus no transcript_path."""
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    name = str(event["event"])
    found: dict[str, Json] = {"session_id": event.get("run_id"), "cwd": str(root), "permission_mode": "default",
                              "hook_event_name": next(key for key, value in EVENTS.items() if value == name)}
    match name:
        case "run.start":
            found |= {"source": SOURCES["SessionStart"]}
        case "run.end":
            found |= {"reason": SOURCES["SessionEnd"]}
        case "agent.before":
            found |= {"prompt": data.get("prompt", "")}
        case "agent.after":
            output = data.get("output")
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            found |= {"stop_hook_active": False, "last_assistant_message": text}
        case _:
            found |= {"tool_name": event.get("subject"), "tool_input": data.get("args", {}), "tool_use_id": data.get("call_id")}
            if name == "call.after":
                found["tool_response"] = data.get("result")
    return found, {"CLAUDE_PROJECT_DIR": str(root)}


class FolderReader:
    """folder:agentdir"""

    def read(self, root: Path, dirs: Sequence[str]) -> AgentFolder:
        """Read the folders in order. A later folder replaces an item with the same name."""
        root = root.resolve()
        loader = _Loader(root)
        for name in dict.fromkeys(dirs):
            folder = root / posixpath.normpath(name)
            if folder == root or not folder.is_relative_to(root) or not folder.resolve().is_relative_to(root):
                raise FolderError(f"agent folder {name}: not a directory below the workflow directory")
            if not folder.is_dir():
                raise FolderError(f"agent folder {name} does not exist")
            loader.folder(folder)
        return AgentFolder(tuple(loader.instructions), tuple(loader.rules.values()), loader.skills, loader.agents,
                           {name: partial(render_command, text) for name, text in loader.commands.items()},
                           tuple(loader.hooks), loader.mcp, loader.files, tuple(loader.unused))


def render_command(text: str, arguments: str) -> str:
    """Replace $ARGUMENTS and $1 to $9 one time. Text in the arguments is never a placeholder."""
    if SHELL.search(text):
        raise FolderError("the command has an embedded shell command. Use a step or a tool")
    if re.search(r"(?<!\\)\$(0(?!\d)|ARGUMENTS\[)", text):
        raise FolderError("the command counts arguments from 0. In unop, $1 is the first argument")
    try:
        words = shlex.split(arguments)
    except ValueError:  # an unbalanced quote, for example an apostrophe
        words = arguments.split()
    used = False

    def replace(match: re.Match[str]) -> str:
        nonlocal used
        if match[0].startswith("\\"):
            return match[0][1:]
        used = True
        if match[1] == "ARGUMENTS":
            return arguments
        return words[int(match[1]) - 1] if int(match[1]) <= len(words) else ""

    result = re.sub(r"\\?\$(ARGUMENTS\b|[1-9](?!\d))", replace, text)
    return result if used or not arguments else f"{result}\n\n{arguments}"


def _glob(pattern: str) -> str:
    """Translate a path glob: ** crosses directories, * and ? do not, {a,b} is a choice, [ab] is a character.

    A pattern without a slash matches in each directory. /*.md matches only in the workflow directory.
    """
    pattern = pattern.removeprefix("./")
    pattern = pattern.removeprefix("/") if "/" in pattern else f"**/{pattern}"
    tokens = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]", "{": "(?:", "}": ")", ",": "|"}
    braces = pattern.count("{") == pattern.count("}") == len(re.findall(r"\{[^{}]*\}", pattern))
    result, inside = "", False
    for token in re.findall(r"\*\*/|\*\*|\[[^\]/]+\]|.", pattern, re.S):
        if len(token) > 2 and token[0] == "[":
            negative = token[1] == "!"
            result += ("[^/" if negative else "[") + re.sub(r"([\\\[^])", r"\\\1", token[2 if negative else 1:-1]) + "]"
            continue
        plain = token in "{}," and (not braces or (token == "," and not inside))
        inside = token == "{" or (inside and token != "}")
        result += re.escape(token) if plain else tokens.get(token, re.escape(token))
    return result
