import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request
from unop_ssh import SshDriver, _read

FAKE = f'''#!{sys.executable}
import os, sys
root = os.path.dirname(os.path.abspath(__file__))
if "-i" in sys.argv:
    key = sys.argv[sys.argv.index("-i") + 1]
    open(root + "/key", "w").write(open(key).read() + oct(os.stat(key).st_mode & 0o777) + " " + key)
command = sys.argv[-1]
open(root + "/log", "a").write(command + "\\n")
if os.path.exists(root + "/down"):
    sys.exit(255)
print("ran " + command)
sys.exit({{"lost": 255, "fails": 3}}.get(command, 0))
'''
WORKFLOW = '''# /// script
# [tool.unop]
# name = "ssh-test"
# [tool.unop.connections.box]
# type = "ssh"
# base_url = "ssh://ops@box.example:2222"
# methods = ["EXEC"]
# paths = ["uptime", "lost", "systemctl status *"]
# ///
from unop import Workflow
wf = Workflow()
@wf.step("look")
async def look(ctx):
    return (await ctx.request("box", "EXEC", {command!r}, irreversible=True)).body
'''


@pytest.fixture
def ssh(tmp_path: Path) -> Path:
    program = tmp_path / "ssh"
    program.write_text(FAKE)
    program.chmod(0o755)
    return program


def send(ssh: Path, command: str, secret: str | None = None) -> Any:
    driver = SshDriver(program=str(ssh))
    request = driver.canonicalize(Request("box", "exec", f"ssh://ops@box.example:2222/{command}", {}))
    return asyncio.run(driver.send(request, secret, "key", 10))


def test_result_and_exit_code(ssh: Path) -> None:
    assert send(ssh, "uptime").body == {"exit_code": 0, "stdout": "ran uptime\n", "stderr": ""}
    assert send(ssh, "fails").status == 3


def test_lost_connection_is_unknown_and_no_session_is_blocked(ssh: Path) -> None:
    assert send(ssh, "lost").effect == "unknown"
    (ssh.parent / "down").touch()
    with pytest.raises(BlockedRequest):
        send(ssh, "uptime")


def test_private_key_is_a_temporary_file(ssh: Path) -> None:
    send(ssh, "uptime", "PRIVATE")
    text, mode, path = (ssh.parent / "key").read_text().replace("\n", " ").split()
    assert (text, mode) == ("PRIVATE", "0o600") and not os.path.exists(path)


@pytest.mark.parametrize("command", ["", "a;b", "a|b", "a&b", "$(a)", "`a`", "a>b", "a\nb", "a'b", 'a"b', "a*", "a\\b", "(a)"])
def test_shell_characters_are_refused(command: str) -> None:
    with pytest.raises(BlockedRequest):
        SshDriver().canonicalize(Request("box", "EXEC", f"ssh://box/{command}", {}))


def cli(ssh: Path, command: str) -> Any:
    home, work = ssh.parent / "home", ssh.parent / "work"
    (home / ".config/unop").mkdir(parents=True)
    work.mkdir()
    (home / ".config/unop/policy.toml").write_text(
        f'[plugins.ssh]\nprogram = "{ssh}"\n[connections.box]\ntype = "ssh"\nbase_url = "ssh://ops@box.example:2222"\n'
        'methods = ["EXEC"]\npaths = ["uptime", "lost", "systemctl status *"]\ngates = { EXEC = "allow" }\n')
    (work / "workflow.py").write_text(WORKFLOW.format(command=command))
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "workflow.py", "--json"], cwd=work,
                          env={"PATH": os.environ["PATH"], "HOME": str(home)}, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60)
    log = ssh.parent / "log"
    return json.loads(done.stdout), log.read_text().split("\n")[:-1] if log.exists() else []


def test_cli_runs_a_permitted_command(ssh: Path) -> None:
    result, log = cli(ssh, "systemctl status nginx")
    assert result["output"]["stdout"] == "ran systemctl status nginx\n" and log == ["true", "systemctl status nginx"]


@pytest.mark.parametrize("command", ["reboot", "systemctl status nginx; reboot", "systemctl status ../x"])
def test_cli_blocks_other_commands(ssh: Path, command: str) -> None:
    result, log = cli(ssh, command)
    assert result["state"] == "FAILED" and log == []


def test_cli_never_repeats_an_unknown_command(ssh: Path) -> None:
    result, log = cli(ssh, "lost")
    assert result["state"] == "NEEDS_OPERATOR"
    work = ssh.parent / "work"
    subprocess.run([sys.executable, "-m", "unop.cli", "resume", result["run_id"], "--json"], cwd=work, timeout=60,
                   env={"PATH": os.environ["PATH"], "HOME": str(ssh.parent / "home")}, stdin=subprocess.DEVNULL)
    assert (ssh.parent / "log").read_text().split("\n")[:-1] == log == ["true", "lost"]


# Negative tests.

KEY = "-----BEGIN TEST KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU\nQyNTUxOQAAACDx7Rk2m1pXh3Zz\n-----END TEST KEY-----\n"


@pytest.mark.parametrize("part", [";", "|", "||", "&", "&&", "$(id)", "${HOME}", "$HOME", "`id`", "\n", "\r", "\r\n", "\0", "\t",
                                  "<", ">", "*", "?", "[a]", "{a,b}", "~", "!", "#", "^", "'", '"', "\\", "\u2028", "\uff1b"])
@pytest.mark.parametrize("form", ["uptime{}", "uptime{}id", "{}uptime"])
def test_shell_syntax_is_blocked(part: str, form: str) -> None:
    with pytest.raises(BlockedRequest):
        SshDriver().canonicalize(Request("box", "EXEC", "ssh://ops@box.example/" + form.format(part), {}))


@pytest.mark.skipif(not shutil.which("ssh"), reason="needs the ssh program")
@pytest.mark.parametrize("value", ["no", "accept-new", "off"])
def test_an_option_cannot_disable_the_host_key_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """The real ssh program shows its final settings for the arguments of the driver."""
    seen: list[list[str]] = []
    driver = SshDriver(options=["-o", f"StrictHostKeyChecking={value}"])

    async def execute(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        seen.append(argv)
        return 0, "", ""

    monkeypatch.setattr(driver, "_execute", execute)
    asyncio.run(driver.send(Request("box", "EXEC", "ssh://ops@box.example/uptime", {}), None, "k", 5))
    assert len(seen) == 2
    for argv in seen:
        shown = subprocess.run([argv[0], "-G", *argv[1:argv.index("--")], "box.example"], capture_output=True, text=True, timeout=20).stdout
        assert "stricthostkeychecking true" in shown and "batchmode yes" in shown


@pytest.mark.parametrize("state", ["down", "up"])
def test_private_key_is_not_in_an_error_or_a_result(ssh: Path, state: str) -> None:
    """The program prints the key, one line of it, and a cut part of it."""
    ssh.write_text("#!/bin/sh\nwhile [ $# -gt 1 ]; do [ \"$1\" = -i ] && key=$2; shift; done\n"
                   f"cat \"$key\" >&2; [ {state} = down ] && exit 255\ncat \"$key\"; sed -n 2p \"$key\"; exit 0\n")
    try:
        shown = str(send(ssh, "uptime", KEY))
    except BlockedRequest as error:
        shown = str(error)
        assert state == "down"
    assert "[REDACTED]" in shown and not any(line in shown for line in KEY.splitlines()[1:3]) and "1pXh3Zz" not in shown


def test_a_wrong_request_names_its_part(ssh: Path) -> None:
    driver = SshDriver(program=str(ssh))
    for args, target, words in (({"timeout": 5, "cwd": "/"}, "ssh://ops@box/uptime", "unknown argument cwd"),
                                ({}, "http://box/uptime", "base_url must start with ssh://")):
        with pytest.raises(BlockedRequest, match=words):
            driver.canonicalize(Request("box", "EXEC", target, args))


def test_a_long_output_says_that_it_is_cut(ssh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("unop_ssh.MAX_OUTPUT", 100_000)
    ssh.write_text("#!/bin/sh\nhead -c 50000000 /dev/zero | tr '\\0' x\n")
    body = send(ssh, "uptime").body
    assert body["truncated"] is True and len(body["stdout"]) == 100_000
    read = asyncio.run(_reader(b"x" * 1_000_000))
    assert len(read) <= 100_000 + 65536


async def _reader(data: bytes) -> bytes:
    stream = asyncio.StreamReader()
    stream.feed_data(data)
    stream.feed_eof()
    return await _read(stream, 100_000)


def test_no_program_and_a_wrong_port_are_refused() -> None:
    with pytest.raises(BlockedRequest, match="cannot start the program /no/ssh"):
        send(Path("/no/ssh"), "uptime")
    with pytest.raises(BlockedRequest, match="[Pp]ort"):
        SshDriver().canonicalize(Request("box", "EXEC", "ssh://ops@box:99999/uptime", {}))


def test_a_cancel_ends_the_program(ssh: Path) -> None:
    ssh.write_text(f"#!/bin/sh\necho $$ > {ssh.parent}/pid\nexec sleep 60\n")

    async def go() -> None:
        driver = SshDriver(program=str(ssh))
        task = asyncio.create_task(driver.send(Request("box", "EXEC", "ssh://ops@box/uptime", {}), None, "k", 30))
        while not (ssh.parent / "pid").exists() or not (ssh.parent / "pid").read_text():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(int((ssh.parent / "pid").read_text()), 0)

    asyncio.run(go())
