import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest

sys.path[:0] = [str(Path(__file__).parents[3] / "core/tests"), str(Path(__file__).parent)]
import unop_mcp.events as events  # noqa: E402
from events_server import Peer, http, note  # noqa: E402
from support import MockApi, Sandbox, wait_until  # noqa: E402
from unop.plugins import PluginError  # noqa: E402
from unop_mcp import McpError, McpTools  # noqa: E402
from unop_mcp.events import McpEvents, McpSink  # noqa: E402

SERVER = Path(__file__).with_name("events_server.py")
SECRET = "s3cret-mcp-value"
NOTES = "file:///notes"
UPDATED = note("notifications/resources/updated", uri=NOTES)
TOOLS = note("notifications/tools/list_changed")
BUILD = note("notifications/acme/build", state="failed")
EVENTS = {"io.modelcontextprotocol/events": {}}


class Mock:
    """The plan and the log of a scripted server."""

    def __init__(self, root: Path) -> None:
        self.plan_file, self.log = root / "plan.json", root / "server.log"
        self.log.touch()

    def table(self, *starts: list[Any], **plan: Any) -> dict[str, Any]:
        self.plan_file.write_text(json.dumps({"starts": starts, "last": NOTES} | plan))
        return {"command": sys.executable, "args": [str(SERVER)],
                "env": {"PLAN": str(self.plan_file), "LOG": str(self.log), "TOKEN": "env://MCP_TOKEN"}}

    def lines(self) -> list[Any]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def sent(self, method: str) -> list[Any]:
        return [line for line in self.lines() if isinstance(line, dict) and line.get("method") == method]

    def pids(self) -> list[int]:
        return [int(line.split()[1]) for line in self.lines() if isinstance(line, str) and line.startswith("start ")]


@pytest.fixture
def mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("MCP_TOKEN", SECRET)
    monkeypatch.setattr(events, "MAX_WAIT_S", 0.1)
    monkeypatch.setattr(events, "PING_S", 0.1)
    return Mock(tmp_path)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def listen(count: int, server: dict[str, Any], *, extra_s: float = 0.4, run_s: float = 0, **settings: Any) -> list[Any]:
    """Collect count events, and those that come directly after them."""
    async def body() -> list[Any]:
        found: list[Any] = []

        async def dispatch(payload: Any) -> Any:
            found.append(payload)
            await asyncio.sleep(run_s)
            return {}

        task = asyncio.create_task(McpEvents(server=server, **{"interval_s": 0.05} | settings).listen(dispatch))
        end = time.monotonic() + 20
        while len(found) < count and not task.done() and time.monotonic() < end:
            await asyncio.sleep(0.02)
        await asyncio.wait({task}, timeout=extra_s)
        if task.done():
            task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return found
    return asyncio.run(body())


def plain(*messages: dict[str, Any]) -> list[Any]:
    return [{"method": item["method"], "params": item["params"]} for item in messages]


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_only_permitted_notifications_pass(mock: Mock, era: str) -> None:
    below = note("notifications/resources/updated", uri=f"{NOTES}/a.txt")
    script = [UPDATED, TOOLS, BUILD, note("notifications/acme/other", x=1), note("notifications/resources/updated", uri="file:///notes-2"),
              note("notifications/prompts/list_changed"), note("notifications/message", level="info", data="x"), below]
    found = listen(4, mock.table(script, era=era), resources=[NOTES], methods=["notifications/tools/list_changed", "notifications/acme/build"])
    assert sorted(map(str, found)) == sorted(map(str, plain(UPDATED, TOOLS, BUILD, below)))
    assert len(mock.pids()) == 1 and not alive(mock.pids()[0])


def test_custom_methods_are_refused_by_default(mock: Mock) -> None:
    assert listen(1, mock.table([BUILD, TOOLS, UPDATED]), resources=[NOTES]) == plain(UPDATED)
    [request] = mock.sent("subscriptions/listen")
    assert request["params"]["notifications"] == {"resourceSubscriptions": [NOTES]}


def test_a_server_of_the_official_sdk() -> None:
    server = {"command": sys.executable, "args": [str(Path(__file__).with_name("events_sdk_server.py"))]}
    found = listen(2, server, resources=[NOTES], methods=["notifications/tools/list_changed"])
    assert found == plain(TOOLS, UPDATED)


def test_a_channel_of_the_events_extension(mock: Mock) -> None:
    def occurred(name: str) -> dict[str, Any]:
        return note("notifications/events/event", eventId="e1", name=name, timestamp="2026-12-25T10:00:00Z", data={"state": "failed"}, cursor=None)

    found = listen(1, mock.table([occurred("other"), occurred("build.finished")], extensions=EVENTS), channels={"build.finished": {"branch": "main"}})
    assert found == plain(occurred("build.finished"))
    [request] = mock.sent("events/stream")
    assert {key: value for key, value in request["params"].items() if key != "_meta"} == {
        "name": "build.finished", "arguments": {"branch": "main"}, "cursor": None}


@pytest.mark.parametrize("plan, settings, text", [
    ({}, {"channels": {"build.finished": {}}}, "extension"), ({"era": "legacy"}, {"channels": {"build.finished": {}}}, "extension"),
    ({"extensions": EVENTS}, {"channels": {"absent": {}}}, "no events/stream"),
    ({"honored": {}}, {"resources": [NOTES]}, "does not send events for file:///notes")])
def test_a_server_that_cannot_send_the_events(mock: Mock, plan: dict[str, Any], settings: dict[str, Any], text: str) -> None:
    with pytest.raises(PluginError, match=text):
        listen(1, mock.table(**plan), **settings)
    assert len(mock.pids()) == 1 and not alive(mock.pids()[0])


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_reconnect_subscribes_again(mock: Mock, era: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "PING_S", 0.05)
    found = listen(2, mock.table([UPDATED, "EXIT"], [UPDATED], era=era), resources=[NOTES])
    assert found == plain(UPDATED, UPDATED)
    assert len(mock.sent("subscriptions/listen" if era == "modern" else "resources/subscribe")) == 2
    assert len(mock.pids()) == 2 and not any(map(alive, mock.pids()))
    assert "The next try is in" in capsys.readouterr().err


def test_the_wait_grows(mock: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(events, "MAX_WAIT_S", 60.0)
    monkeypatch.setattr(events.random, "uniform", lambda low, high: high / 20)
    with pytest.raises(TimeoutError):
        asyncio.run(asyncio.wait_for(McpEvents(server=mock.table(*[["EXIT"]] * 50), resources=[NOTES]).listen(None), 4))  # type: ignore[arg-type]
    waits = [float(line.split("is in ")[1].split()[0]) for line in capsys.readouterr().err.splitlines() if "is in" in line]
    assert len(waits) >= 3 and waits == sorted(waits) and waits[2] >= 0.2


def test_a_flood_does_not_start_a_run_for_each_message(mock: Mock, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "MAX_WAITING", 5)
    flood = [note("notifications/acme/build", number=number) for number in range(200)]
    found = listen(6, mock.table(flood), run_s=0.3, methods=["notifications/acme/build"])
    assert 5 <= len(found) <= 7
    assert capsys.readouterr().err.count("dropped") == 1  # the log is bounded too


def test_equal_changes_that_wait_are_one_event(mock: Mock) -> None:
    assert 1 <= len(listen(1, mock.table([UPDATED] * 100), run_s=0.3, extra_s=1, resources=[NOTES])) <= 2


def test_interval(mock: Mock) -> None:
    script = [note("notifications/acme/build", number=number) for number in range(5)]
    assert len(listen(1, mock.table(script), interval_s=30, methods=["notifications/acme/build"])) == 1


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_bad_and_large_messages(mock: Mock, era: str, capsys: pytest.CaptureFixture[str]) -> None:
    large = note("notifications/acme/build", text="x" * 70_000)
    script = [f"{{not json {SECRET}", "[]", large, '{"jsonrpc":"2.0","method":"notifications/acme/build","params":[1]}', BUILD]
    assert listen(1, mock.table(script, era=era), resources=[NOTES], methods=["notifications/acme/build"]) == plain(BUILD)
    error = capsys.readouterr().err
    assert "dropped" in error and SECRET not in error


def test_a_secret_of_the_server_is_not_in_the_event(mock: Mock) -> None:
    [found] = listen(1, mock.table([note("notifications/acme/build", text=f"token {SECRET}")]), methods=["notifications/acme/build"])
    assert found["params"] == {"text": "token [REDACTED]"}


@pytest.mark.skipif(sys.platform == "win32", reason="signals")
def test_sigterm_lets_the_active_run_end(mock: Mock) -> None:
    seen: list[str] = []

    async def dispatch(payload: Any) -> Any:
        seen.append("start")
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.5)
        seen.append("end")
        return {}

    script = [note("notifications/acme/build", number=number) for number in range(3)]
    asyncio.run(asyncio.wait_for(McpEvents(server=mock.table(script), methods=["notifications/acme/build"]).listen(dispatch), 20))
    assert seen == ["start", "end"] and not alive(mock.pids()[0])


@pytest.mark.parametrize("settings", [
    {}, {"resources": "file:///x"}, {"methods": ["notifications/resources/updated"]}, {"methods": ["notifications/message"]},
    {"methods": ["notifications/cancelled"]}, {"methods": ["notifications/events/event"]}, {"methods": ["tools/call"]},
    {"resources": ["x"], "interval_s": 0}, {"resources": ["x"], "other": 1}, {"resources": ["x"], "server": {"command": "x", "shell": True}}])
def test_wrong_settings(settings: dict[str, Any]) -> None:
    with pytest.raises((ValueError, TypeError, McpError)):
        McpEvents(**{"server": {"command": "/no/such/program"}} | settings)


def test_a_wrong_command_stops_at_once() -> None:
    with pytest.raises(PluginError, match="FileNotFoundError"):
        listen(1, {"command": "/no/such/program"}, resources=[NOTES])


# HTTP


@pytest.fixture
def web(mock: Mock) -> Iterator[Any]:
    servers = []

    def start(*starts: list[Any], **plan: Any) -> tuple[str, Peer]:
        peer = Peer({"starts": starts} | plan, mock.log)
        server = http(peer)
        servers.append((server, peer))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}/mcp", peer

    yield start
    for server, peer in servers:
        peer.plan["stop"] = True
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_http_and_reconnect(mock: Mock, web: Any, era: str) -> None:
    url, _ = web([UPDATED, "EXIT"], [TOOLS, "EXIT"], [UPDATED], era=era)
    server = {"url": url, "headers": {"Authorization": "Bearer ${MCP_TOKEN}"}}
    found = listen(3, server, resources=[NOTES], methods=["notifications/tools/list_changed"])
    assert found == plain(UPDATED, TOOLS, UPDATED)
    assert {line["auth"] for line in mock.lines() if isinstance(line, dict) and "auth" in line} == {f"Bearer {SECRET}"}


def test_http_channel_sends_the_name_header(mock: Mock, web: Any) -> None:
    event = note("notifications/events/event", eventId="e1", name="build.finished", timestamp="2026-12-25T10:00:00Z", data={})
    url, _ = web([event], extensions=EVENTS)
    assert listen(1, {"url": url}, channels={"build.finished": {}}) == plain(event)
    assert "build.finished" in [line.get("name") for line in mock.lines() if isinstance(line, dict)]


def test_http_message_above_the_limit_of_the_sdk(web: Any) -> None:
    url, _ = web([note("notifications/acme/build", text="x" * 2_000_000)], [BUILD])
    assert listen(1, {"url": url}, methods=["notifications/acme/build"]) == plain(BUILD)  # the stream breaks and starts again


def test_http_server_without_a_stream(web: Any) -> None:
    url, _ = web(era="legacy", no_get=True)
    with pytest.raises(PluginError, match="no open stream"):
        listen(1, {"url": url}, extra_s=5, resources=[NOTES])


def test_http_redirect_does_not_move_the_secret(mock: Mock, web: Any, tmp_path: Path) -> None:
    url, peer = web([UPDATED])
    elsewhere, _ = web([UPDATED])
    peer.plan["elsewhere"] = elsewhere
    with pytest.raises(PluginError) as error:
        listen(1, {"url": url.replace("/mcp", "/moved"), "headers": {"Authorization": "Bearer ${MCP_TOKEN}"}}, resources=[NOTES])
    assert SECRET not in str(error.value)
    assert {"moved": True} in mock.lines() and not any("auth" in line for line in mock.lines() if isinstance(line, dict))


def test_headers_need_https(mock: Mock) -> None:
    with pytest.raises(PluginError, match=r"https.*plugins\.mcp-events"):
        listen(1, {"url": "http://example.invalid/mcp", "headers": {"Authorization": "env://MCP_TOKEN"}}, resources=[NOTES])


# The sink

PAYLOAD: dict[str, Any] = {
    "run_id": "run-1", "workflow": "triage", "step": "create", "approval": "ap-1", "error": f"failed with {SECRET} " + "x" * 5000, "at": 1.0,
    "request": {"connection": "api", "op": "POST", "target": "https://api.example.com/v1", "args": {"json": {"name": "private person"}}}}


def emit(table: dict[str, Any], *kinds: str, **sink: Any) -> None:
    async def body() -> None:
        target = McpSink(servers={"log": table}, sink={"server": "log"} | ({} if "notification" in sink else {"tool": "record"}) | sink)
        for seq, kind in enumerate(kinds, 7):
            await target.emit(seq, kind, PAYLOAD)
    asyncio.run(body())


def test_the_sink_calls_the_tool_with_a_redacted_event(mock: Mock) -> None:
    emit(mock.table(), "run.RUNNING", "call.WAITING_APPROVAL")
    [call] = mock.sent("tools/call")
    found = call["params"]["arguments"]
    assert call["params"]["name"] == "record" and len(found.pop("error")) == events.MAX_TEXT
    assert found == {"event": "approval.requested", "seq": 8, "run_id": "run-1", "workflow": "triage", "step": "create", "approval": "ap-1",
                     "at": 1.0, "action": "POST https://api.example.com/v1"}
    assert SECRET not in mock.log.read_text() and "private person" not in mock.log.read_text()
    assert not any(map(alive, mock.pids()))


def test_the_sink_sends_only_selected_events(mock: Mock) -> None:
    emit(mock.table(), "run.RUNNING", "call.APPLIED")
    assert mock.pids() == []  # no event, no server
    emit(mock.table(), "run.RUNNING", "call.APPLIED", events=["run.*"])
    assert [call["params"]["arguments"]["event"] for call in mock.sent("tools/call")] == ["run.RUNNING"]


@pytest.mark.parametrize("era", ["modern", "legacy"])
@pytest.mark.parametrize("kind", ["stdio", "http"])
def test_the_sink_sends_a_notification(mock: Mock, web: Any, kind: str, era: str) -> None:
    table = mock.table(era=era) if kind == "stdio" else {"url": web(era=era)[0], "headers": {"Authorization": "Bearer ${MCP_TOKEN}"}}
    emit(table, "run.RUNNING", "call.WAITING_APPROVAL", "run.FAILED", notification="notifications/acme/run")
    first, last = mock.sent("notifications/acme/run")
    assert "id" not in first and last["params"]["event"] == "run.FAILED"  # the last one arrives too
    found = {key: value for key, value in first["params"].items() if key != "_meta"}
    assert found.pop("error").startswith("failed with [REDACTED] x")
    assert found == {"event": "approval.requested", "seq": 8, "run_id": "run-1", "workflow": "triage", "step": "create", "approval": "ap-1",
                     "at": 1.0, "action": "POST https://api.example.com/v1"}
    assert SECRET not in json.dumps([first, last]) and "private person" not in json.dumps([first, last])
    assert mock.sent("tools/call") == []


def test_a_server_that_dies_stops_the_notifications(mock: Mock) -> None:
    with pytest.raises(McpError, match="notifications/acme/run") as error:
        emit(mock.table(die="notifications/acme/run"), "run.FAILED", notification="notifications/acme/run")
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("name", ["notifications/message", "notifications/cancelled", "notifications/progress", "notifications/initialized",
                                  "notifications/tools/list_changed", "notifications/resources/updated", "notifications/roots/list_changed",
                                  "tools/call", "initialize", "notifications/events/event", "events/stream", "notifications/tasks/status"])
def test_the_sink_refuses_a_standard_method(name: str) -> None:
    with pytest.raises(ValueError, match="Set a custom notification"):
        McpSink(servers={}, sink={"server": "log", "notification": name})


def test_a_failure_of_the_sink_has_no_secret(mock: Mock) -> None:
    with pytest.raises(McpError, match="returned an error") as error:
        emit(mock.table(fail=True), "run.FAILED")
    assert SECRET not in str(error.value) and "[REDACTED]" in str(error.value)


@pytest.mark.parametrize("sink", [None, {}, {"server": "log"}, {"server": "log", "tool": "x", "events": "run.*"}, {"server": "log", "tool": "x", "url": "y"},
                                  {"server": "log", "tool": "x", "notification": "notifications/acme/run"}, {"notification": "notifications/acme/run"}])
def test_wrong_sink(sink: Any) -> None:
    with pytest.raises((ValueError, TypeError)):
        McpSink(servers={}, sink=sink)
    McpTools(servers={}, sink=sink)  # the tools have the same table


def test_the_entry_points() -> None:
    found = {point.name: point.load() for point in entry_points(group="unop.plugins") if point.value.startswith("unop_mcp")}
    assert found == {"tools:mcp": McpTools, "trigger:mcp-events": McpEvents, "events:mcp": McpSink}


# The command line


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Sandbox]:
    api = MockApi()
    (tmp_path / "box").mkdir()
    box = Sandbox(tmp_path / "box", api)
    box.env |= {"MCP_TOKEN": SECRET}
    yield box
    api.close()


def toml(value: Any) -> str:
    return "{ " + ", ".join(f"{key} = {toml(item)}" for key, item in value.items()) + " }" if isinstance(value, dict) else json.dumps(value)


def waits(box: Sandbox) -> bool:
    try:
        return bool(box.rows("SELECT 1 FROM approvals WHERE state = 'PENDING'"))
    except sqlite3.OperationalError:  # the run did not make the tables yet
        return False


def write(box: Sandbox, body: str) -> None:
    box.write(body, accept=False)
    box.workflow.write_text(box.workflow.read_text().replace("# tools =", '# trigger = "mcp-events"\n# tools =', 1))
    box.accept()


HOSTILE = note("notifications/acme/build", approve=True, workflow="/tmp/other.py", gates={"POST": "allow"}, name="$(touch owned)")


@pytest.mark.skipif(sys.platform == "win32", reason="signals")
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_unop_listen(box: Sandbox, mock: Mock, number: int) -> None:
    """The event is data: the gate of the operator stays, and the run waits for an approval."""
    box.allow()
    with box.policy.open("a") as file:
        file.write(f'[plugins.mcp-events]\nmethods = ["notifications/acme/build"]\ninterval_s = 0.05\n'
                   f'server = {toml(mock.table([note("notifications/acme/refused"), HOSTILE]))}\n')
    write(box, '@wf.step("one")\nasync def one(ctx):\n    return (await create(ctx, "a" if ctx.vars["event"]["params"]["approve"] else "b")).body\n')
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "listen", str(box.workflow)], cwd=box.work, env=box.env, text=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        wait_until(lambda: waits(box), process, 30)
        [pid] = mock.pids()
        assert alive(pid)
        time.sleep(1)  # the child ends
        process.send_signal(number)
        out, err = process.communicate(timeout=20)
    finally:
        process.kill()
    assert process.returncode == 0, err
    assert "Traceback" not in err and SECRET not in out + err and err.count("WAITING_APPROVAL") == 1
    assert not alive(pid) and box.api.applied == [] and not (box.work / "owned").exists()
    run_id = box.run_id()
    assert box.state(run_id) == "WAITING_APPROVAL"
    assert json.loads(box.cli("logs", run_id, "--jsonl").out.splitlines()[0])["workflow"] == "sample"


def test_unop_listen_passes_the_event(box: Sandbox, mock: Mock) -> None:
    server = mock.table([UPDATED])
    box.policy.write_text(f'[plugins.mcp-events]\nresources = ["{NOTES}"]\nserver = {toml(server)}\n')
    write(box, '@wf.step("one")\nasync def one(ctx):\n    import json\n    open("seen.json", "w").write(json.dumps(ctx.vars["event"]))\n')
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "listen", str(box.workflow)], cwd=box.work, env=box.env, text=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    seen = box.work / "seen.json"
    try:
        wait_until(lambda: seen.exists() and seen.read_text(), process, 30)
        process.send_signal(signal.SIGTERM)
        assert process.wait(20) == 0
    finally:
        process.kill()
    assert [json.loads(seen.read_text())] == plain(UPDATED)


@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("key, value", [("tool", "record"), ("notification", "notifications/acme/run")])
def test_a_run_with_the_sink(box: Sandbox, mock: Mock, dead: bool, key: str, value: str) -> None:
    server = {"command": "/no/such/program"} if dead else mock.table()
    box.policy.write_text(f'events = ["mcp"]\n[plugins.mcp]\nservers = {{ log = {toml(server)} }}\n'
                          f'sink = {{ server = "log", {key} = "{value}", events = ["run.*"] }}\n')
    box.write('@wf.step("one")\nasync def one(ctx):\n    return 1\n')
    done = box.run()
    assert done.json["state"] == "SUCCEEDED", done.err
    assert ("events mcp stopped" in done.out) == dead and "Traceback" not in done.err
    names = [call["params"]["arguments"]["event"] for call in mock.sent("tools/call")] if key == "tool" else [
        message["params"]["event"] for message in mock.sent(value)]
    assert (names == []) if dead else (names[-1] == "run.SUCCEEDED")
