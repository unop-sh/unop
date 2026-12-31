"""Real sockets on this computer: UDP, TCP, and TLS, for the trigger and for the event sink."""

import asyncio
import contextlib
import json
import logging
import logging.handlers
import os
import re
import socket
import ssl
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from unop_syslog import MAX_WAITING, Syslog, SyslogError, build, parse

PLAIN = b"<34>1 2003-10-11T22:14:15.003Z mymachine.example.com su - ID47 - \xef\xbb\xbf'su root' failed for lonvick on /dev/pts/8"
RICH = (b'<165>1 2003-10-11T22:14:15.003Z mymachine.example.com evntslog - ID47 [exampleSDID@32473 iut="3" eventSource="Application" eventID="1011"]'
        b'[examplePriority@32473 class="high"] \xef\xbb\xbfAn application event log entry...')


def free(kind: socket.SocketKind = socket.SOCK_STREAM) -> int:
    with socket.socket(type=kind) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="session")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("pki")
    for name in ("server", "client"):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                        "-keyout", str(folder / f"{name}.key"), "-out", str(folder / f"{name}.pem")], check=True, capture_output=True)
    return folder


# The format

def test_the_examples_of_the_rfc() -> None:
    first = parse(PLAIN)
    assert first == {"facility": "auth", "severity": "crit", "level": 2, "timestamp": "2003-10-11T22:14:15.003Z", "host": "mymachine.example.com", "app": "su", "procid": None,
                     "msgid": "ID47", "data": {}, "message": "'su root' failed for lonvick on /dev/pts/8"}
    second = parse(RICH)
    assert second["data"] == {"exampleSDID@32473": {"iut": "3", "eventSource": "Application", "eventID": "1011"}, "examplePriority@32473": {"class": "high"}}
    assert (second["facility"], second["severity"], second["message"]) == ("local4", "notice", "An application event log entry...")
    assert parse(b"<0>1 - - - - - -")["message"] == ""
    assert parse(rb'<191>1 - - - - - [a@1 b="x \"q\" \] \\ \n" b="2"] m')["data"] == {"a@1": {"b": ['x "q" ] \\ \\n', "2"]}}


@pytest.mark.parametrize("raw", [b"", b"hello", b"<192>1 - - - - - -", b"<01>1 - - - - - -", b"<1>2 - - - - - -", b"<1>1 - - - - -", b'<1>1 - - - - - [a b="1" m', b"<1>1 - - - - - x m",
                                 b'<1>1 - - - - - [a b="1"]m', b'<1>1 - - - - - [a b="1"][a b="2"] m', b"<1>1 - " + b"h" * 256 + b" - - - - m"])
def test_a_wrong_message_is_refused(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse(raw)


def test_the_older_format_has_a_clear_answer() -> None:
    with pytest.raises(ValueError, match="RFC 3164"):
        parse(b"<34>Oct 11 22:14:15 mymachine su: 'su root' failed")


def test_a_value_cannot_add_a_field_or_a_line() -> None:
    raw = build(3, 16, "my app", "host name", "run.FAILED", {"error": 'a"] [evil@1 x="1"]\n<0>1 b\\'}, "one\r\n<0>1 two\x00", 0.5)
    assert b"\n" not in raw and b"\r" not in raw and raw.startswith(b"<131>1 1970-01-01T00:00:00.500Z host-name my-app ")
    event: Any = parse(raw)
    assert event["data"] == {"unop@32473": {"error": 'a"] [evil@1 x="1"] <0>1 b\\'}} and event["message"] == "one  <0>1 two "


# The trigger

class Runs:
    def __init__(self, count: int, state: str = "SUCCEEDED") -> None:
        self.events: list[Any] = []
        self.done = asyncio.Event()
        self.count, self.state = count, state

    async def __call__(self, event: Mapping[str, Any]) -> dict[str, Any]:
        self.events.append(event)
        if len(self.events) >= self.count:
            self.done.set()
        return {"state": self.state}


async def listening(driver: Syslog, runs: Runs, send: Callable[[], Awaitable[None]]) -> None:
    task = asyncio.create_task(driver.listen(runs))
    await asyncio.sleep(0.2)
    try:
        await send()
        await asyncio.wait_for(runs.done.wait(), 5)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def message(app: str = "sshd", severity: int = 3, host: str = "web-1", facility: int = 4, text: str = "x") -> bytes:
    return f"<{facility * 8 + severity}>1 - {host} {app} - - - {text}".encode()


def test_udp_with_all_filters(capsys: pytest.CaptureFixture[str]) -> None:
    port = free(socket.SOCK_DGRAM)

    async def send() -> None:
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            for raw in (message("cron"), message(severity=4), message(host="db-1"), message(facility=3), b"junk\nline", message(text="y" * 600), message(text="good")):
                sock.sendto(raw, ("127.0.0.1", port))

    runs = Runs(1)
    asyncio.run(listening(Syslog(listen=f"udp://127.0.0.1:{port}", severity="err", facilities=["auth"], hosts=["web-*"], apps=["sshd"], max_bytes=500), runs, send))
    assert [event["message"] for event in runs.events] == ["good"] and runs.events[0]["sender"] == "127.0.0.1"
    errors = capsys.readouterr().err
    assert "not an RFC 5424 message" in errors and "The limit is 500" in errors and errors.count("\n") == 2


def test_tcp_reads_both_framings_in_one_connection() -> None:
    port = free()

    async def send() -> None:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        one, two = message(text="with\na line break"), message(text="two")
        for part in (f"{len(one)} ".encode() + one[:10], one[10:] + two + b"\r\n", message(text="three") + b"\n"):  # a message can come in pieces
            writer.write(part)
            await writer.drain()
            await asyncio.sleep(0.02)
        writer.close()

    runs = Runs(3)
    asyncio.run(listening(Syslog(listen=f"tcp://127.0.0.1:{port}"), runs, send))
    assert [event["message"] for event in runs.events] == ["with\na line break", "two", "three"]


@pytest.mark.parametrize("raw, text", [(b"99999 <1>1", "The limit is 8192"), (b"<" + b"a" * 20000, "too long"), (b"GET / HTTP/1.1\r\n\r\n", "neither a size"), (b"50 <1>1 -", "has no end")])
def test_a_wrong_stream_closes_only_that_connection(raw: bytes, text: str, capsys: pytest.CaptureFixture[str]) -> None:
    port = free()

    async def send() -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(raw)
        writer.write_eof()
        with contextlib.suppress(OSError):
            assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(message(text="next") + b"\n")
        writer.close()

    runs = Runs(1)
    asyncio.run(listening(Syslog(listen=f"tcp://127.0.0.1:{port}"), runs, send))
    assert [event["message"] for event in runs.events] == ["next"] and text in capsys.readouterr().err


def test_tls_needs_the_certificate_of_the_sender(pki: Path) -> None:
    port = free()
    refused = []

    async def send() -> None:
        for name in (None, "client"):
            context = ssl.create_default_context(cafile=str(pki / "server.pem"))
            if name:
                context.load_cert_chain(pki / "client.pem", pki / "client.key")
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context)
                writer.write(message(text=str(name)) + b"\n")
                await writer.drain()
                if not name:
                    assert await reader.read() == b""
                    refused.append("closed")
                writer.close()
            except OSError as error:
                refused.append(type(error).__name__)

    runs = Runs(1)
    asyncio.run(listening(Syslog(listen=f"tls://127.0.0.1:{port}", cert_file=str(pki / "server.pem"), key_file=str(pki / "server.key"), client_ca_file=str(pki / "client.pem")), runs, send))
    assert [event["message"] for event in runs.events] == ["client"] and len(refused) == 1


def test_only_known_senders() -> None:
    driver = Syslog(listen="udp://0.0.0.0:5514", sources=["10.0.5.0/24", "fd00::/8"])
    assert [driver.known(ip) for ip in ("10.0.5.9", "::ffff:10.0.5.9", "fd00::1%en0", "10.0.6.1", "127.0.0.1", "::1")] == [True, True, True, False, False, False]
    assert Syslog(listen="udp://localhost").known("127.0.0.1") and not Syslog(listen="udp://localhost").known("10.0.5.9")


def test_a_full_queue_shows_the_number_that_was_dropped(capsys: pytest.CaptureFixture[str]) -> None:
    driver, waiting = Syslog(), asyncio.Queue[Any](MAX_WAITING)
    for _ in range(MAX_WAITING + 10):
        driver.take(message(), "s", waiting)
    assert waiting.qsize() == MAX_WAITING and re.findall(r"(\d+) messages had no run", capsys.readouterr().err) == ["1", "10"]


def test_a_workflow_that_does_not_start_stops_the_trigger() -> None:
    port = free(socket.SOCK_DGRAM)

    async def go() -> None:
        task = asyncio.create_task(Syslog(listen=f"udp://127.0.0.1:{port}").listen(Runs(1, "REFUSED")))
        await asyncio.sleep(0.2)
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.sendto(message(), ("127.0.0.1", port))
        await asyncio.wait_for(task, 5)

    with pytest.raises(SyslogError, match="did not start"):
        asyncio.run(go())


def test_the_handler_of_python_can_send(caplog: pytest.LogCaptureFixture) -> None:
    """logging.handlers.SysLogHandler is a different program that sends syslog. It writes the older head, thus the test gives the rest."""
    port = free(socket.SOCK_DGRAM)

    async def send() -> None:
        handler = logging.handlers.SysLogHandler(("127.0.0.1", port), facility=logging.handlers.SysLogHandler.LOG_AUTH)
        handler.setFormatter(logging.Formatter("1 - web-1 sshd - - - %(message)s"))
        handler.handle(logging.LogRecord("x", logging.ERROR, "", 0, "from python", None, None))
        handler.close()

    runs = Runs(1)
    asyncio.run(listening(Syslog(listen=f"udp://127.0.0.1:{port}"), runs, send))
    assert (runs.events[0]["message"], runs.events[0]["facility"], runs.events[0]["severity"]) == ("from python", "auth", "err")


# The settings

@pytest.mark.parametrize("table, text", [
    ({"listen": "udp://0.0.0.0:514"}, "sources is necessary"), ({"listen": "udp://[::]:514"}, "sources is necessary"), ({"listen": "http://127.0.0.1"}, "udp://"),
    ({"listen": "tls://127.0.0.1"}, "cert_file"), ({"listen": "tcp://127.0.0.1", "client_ca_file": "x"}, "tls://"), ({"severity": "bad"}, "severity must"),
    ({"facilities": ["x"]}, "no facility x"), ({"apps": "sshd"}, "apps must be a list"), ({"url": "udp://u:p@h"}, "udp://"), ({"max_bytes": 1}, "max_bytes"), ({"sources": ["10.0.0.1/8"]}, "host bits")])
def test_a_wrong_setting_is_refused(table: dict[str, Any], text: str) -> None:
    with pytest.raises(ValueError, match=re.escape(text)):
        Syslog(**table)


# The event sink

PAYLOAD: dict[str, Any] = {"run_id": "r-1", "workflow": "nightly", "step": "copy", "approval": None, "error": 'no "disk"]\nleft', "at": 1767000000.5,
                           "request": {"op": "POST", "target": "https://x/y", "args": {"json": {"name": "PERSONAL"}}}}


def emitted(sink: Syslog, kind: str = "run.FAILED") -> None:
    asyncio.run(sink.emit(7, kind, PAYLOAD))


def test_the_sink_sends_one_message_for_each_event() -> None:
    with socket.socket(type=socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(5)
        sink = Syslog(url=f"udp://127.0.0.1:{server.getsockname()[1]}")
        emitted(sink, "attempt.RUNNING")  # not in events
        emitted(sink)
        raw = server.recv(65536)
        emitted(sink, "call.WAITING_APPROVAL")
        second: Any = parse(server.recv(65536))
    event: Any = parse(raw)
    assert (event["facility"], event["severity"], event["app"], event["msgid"], event["timestamp"]) == ("local0", "err", "unop", "run.FAILED", "2025-12-29T09:20:00.500Z")
    fields = event["data"]["unop@32473"]
    assert fields == {"event": "run.FAILED", "seq": "7", "run_id": "r-1", "workflow": "nightly", "step": "copy", "error": 'no "disk"] left', "action": "POST https://x/y"}
    assert b"PERSONAL" not in raw and (second["msgid"], second["severity"]) == ("approval.requested", "notice")


def test_the_sink_over_tls_checks_the_certificate(pki: Path) -> None:
    got: list[bytes] = []

    async def go() -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pki / "server.pem", pki / "server.key")

        async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            size = int((await reader.readuntil(b" ")).decode())
            got.append(await reader.readexactly(size))
            writer.close()

        server = await asyncio.start_server(client, "127.0.0.1", 0, ssl=context)
        url = f"tls://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        with pytest.raises(SyslogError, match="set ca_file"):
            await Syslog(url=url).emit(1, "run.FAILED", PAYLOAD)
        await Syslog(url=url, ca_file=str(pki / "server.pem")).emit(1, "run.FAILED", PAYLOAD)
        await asyncio.sleep(0.1)
        server.close()

    asyncio.run(go())
    assert len(got) == 1 and parse(got[0])["msgid"] == "run.FAILED"


def test_a_log_server_that_does_not_answer_is_an_error() -> None:
    with pytest.raises(SyslogError, match="did not get the event: ConnectionRefusedError"):
        emitted(Syslog(url=f"tcp://127.0.0.1:{free()}"))


def test_a_run_sends_its_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The kernel, the plugin, and a UDP server. The secret of the run is not in a message."""
    with socket.socket(type=socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(5)
        (tmp_path / "config.toml").write_text(f'events = ["syslog"]\n[workflow]\nname = "w"\n[plugins.syslog]\nurl = "udp://127.0.0.1:{server.getsockname()[1]}"\nevents = ["*"]\n')
        (tmp_path / "workflow.py").write_text('# /// script\n# dependencies = ["unop"]\n# ///\nfrom unop import Workflow\nwf = Workflow()\n@wf.step("one")\nasync def one(ctx):\n    raise ValueError("broken")\n')
        home = tmp_path / "home"
        env = {"PATH": os.environ["PATH"], "HOME": str(home)}
        accept = ("import pathlib\nfrom unop import manifest, policy\nm = manifest.load(pathlib.Path('workflow.py'))\n"
                  "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))")
        subprocess.run([sys.executable, "-c", accept], cwd=tmp_path, env=env, check=True)
        done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "workflow.py", "--json"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
        assert json.loads(done.stdout)["state"] == "FAILED", done.stderr
        server.settimeout(0.5)
        kinds = []
        with contextlib.suppress(TimeoutError):
            while True:
                kinds.append(parse(server.recv(65536))["msgid"])
    assert "step.failed" in kinds and kinds[-1] == "run.FAILED"
