"""The same with net-snmp: snmpd as the device and snmptrap as the sender. UNOP_TEST_SNMP=1 starts both on this computer."""

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import Request, Response
from unop_snmp import Snmp, TrapTrigger

pytestmark = pytest.mark.skipif(not os.environ.get("UNOP_TEST_SNMP"), reason="set UNOP_TEST_SNMP=1 on a computer with snmpd and snmptrap")
CONTACT = "1.3.6.1.2.1.1.4.0"
HASHES = {"sha": "SHA", "sha256": "SHA-256", "sha512": "SHA-512", "md5": "MD5"}


def free() -> int:
    with socket.socket(type=socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def agent(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    folder, port = tmp_path_factory.mktemp("snmpd"), free()
    users = "".join(f"createUser u-{name} {kind} auth-secret-1 AES aes-secret-2\nrwuser u-{name} priv\n" for name, kind in HASHES.items())
    (folder / "snmpd.conf").write_text(f"agentAddress udp:127.0.0.1:{port}\nrwcommunity c0mmunity 127.0.0.1\n{users}")
    log = (folder / "log").open("wb")
    process = subprocess.Popen([shutil.which("snmpd") or "/usr/sbin/snmpd", "-f", "-Lo", "-C", "-c", str(folder / "snmpd.conf"), "-p", str(folder / "pid"), "-I", "-smux"],
                               env={**os.environ, "SNMP_PERSISTENT_DIR": str(folder)}, stdout=log, stderr=log)
    time.sleep(2)
    assert process.poll() is None, (folder / "log").read_text()
    yield port
    process.terminate()
    process.wait()


def ask(port: int, driver: Snmp, secret: str, op: str, oid: str, **args: Any) -> Response:
    return asyncio.run(driver.send(driver.canonicalize(Request("s", op, f"snmp://127.0.0.1:{port}/{oid}", args)), secret, "k", 8))


@pytest.mark.parametrize("auth", HASHES)
def test_version_3_with_each_hash(agent: int, auth: str) -> None:
    driver, secret = Snmp(auth=auth), f"u-{auth}:auth-secret-1:aes-secret-2"
    walk: Any = ask(agent, driver, secret, "WALK", "1.3.6.1.2.1.1").body
    assert walk["complete"] and {row["oid"] for row in walk["values"]} >= {CONTACT, "1.3.6.1.2.1.1.5.0"}
    changed: Any = ask(agent, driver, secret, "SET", CONTACT, type="string", value=f"desk {auth}").body
    assert changed["value"] == f"desk {auth}"
    assert ask(agent, driver, secret, "GET", CONTACT).body == {"oid": CONTACT, "type": "string", "value": f"desk {auth}"}
    before = changed["before"]
    ask(agent, driver, secret, "SET", CONTACT, type=before["type"], value=before["value"])
    assert ask(agent, driver, secret, "GET", CONTACT).body == before


def test_version_2c_and_a_long_walk(agent: int) -> None:
    driver = Snmp(version="2c")
    walk: Any = ask(agent, driver, "c0mmunity", "WALK", "1.3.6.1.2.1", limit=300).body
    assert len(walk["values"]) == 300 and not walk["complete"]


def test_the_refusals_of_the_device(agent: int) -> None:
    good = "u-sha256:auth-secret-1:aes-secret-2"
    assert "refused: notWritable" in str(ask(agent, Snmp(), good, "SET", "1.3.6.1.2.1.1.3.0", type="ticks", value=1).body)
    assert "refused: wrongType" in str(ask(agent, Snmp(), good, "SET", CONTACT, type="int", value=1).body)
    assert "does not know this user" in str(ask(agent, Snmp(), "nobody:auth-secret-1:aes-secret-2", "GET", CONTACT).body)
    assert "password for the authentication" in str(ask(agent, Snmp(), "u-sha256:auth-secret-X:aes-secret-2", "GET", CONTACT).body)
    assert "password for AES" in str(ask(agent, Snmp(), "u-sha256:auth-secret-1:aes-secret-X", "GET", CONTACT).body) or ask(agent, Snmp(), "u-sha256:auth-secret-1:aes-secret-X", "GET", CONTACT).effect == "none"


@pytest.mark.parametrize("version", ["3", "2c", "2c-inform", "1"])
def test_snmptrap_starts_a_run(version: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    port = free()
    where = f"127.0.0.1:{port}"
    down = ["", "1.3.6.1.6.3.1.1.5.3", "1.3.6.1.2.1.2.2.1.1.12", "i", "12"]
    command = {"3": ["-v3", "-e", "0x8000000001020304", "-u", "ops", "-l", "authPriv", "-a", "SHA-256", "-A", "auth-secret-1", "-x", "AES", "-X", "aes-secret-2", where, *down],
               "2c": ["-v2c", "-c", "c0mmunity", where, *down], "2c-inform": ["-v2c", "-c", "c0mmunity", "-Ci", "-r", "0", where, *down],
               "1": ["-v1", "-c", "c0mmunity", where, "1.3.6.1.4.1.9", "10.0.0.7", "2", "0", "", "1.3.6.1.2.1.2.2.1.1.12", "i", "12"]}[version]
    monkeypatch.setenv("TRAP_LOGIN", "ops:auth-secret-1:aes-secret-2" if version == "3" else "c0mmunity")
    events: list[Any] = []

    async def go() -> int | None:
        done = asyncio.Event()

        async def dispatch(event: Mapping[str, Any]) -> dict[str, Any]:
            events.append(event)
            done.set()
            return {"state": "SUCCEEDED"}

        task = asyncio.create_task(TrapTrigger(listen=where, version="3" if version == "3" else "2c", secret_ref="env://TRAP_LOGIN").listen(dispatch))
        await asyncio.sleep(0.2)
        process = await asyncio.create_subprocess_exec("snmptrap", *command, env={**os.environ, "SNMP_PERSISTENT_DIR": str(tmp_path)})
        await asyncio.wait_for(done.wait(), 8)
        await process.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return process.returncode

    assert asyncio.run(go()) == 0  # for an inform: snmptrap got the answer
    assert events[0]["name"] == "linkDown" and {"oid": "1.3.6.1.2.1.2.2.1.1.12", "type": "int", "value": 12} in events[0]["values"]
