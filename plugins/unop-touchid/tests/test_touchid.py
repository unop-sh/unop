import asyncio
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import unop_touchid
from unop.contracts import Action, Request
from unop_touchid import TouchIdApprovalDriver, prompt

# A verifier program. It writes its process ID and the question to a file, then does what its argument says.
FAKE = """import json, os, sys, time
ask = json.load(sys.stdin)
open(sys.argv[1], "a").write(json.dumps(ask | {"pid": os.getpid(), "env": sorted(os.environ)}) + "\\n")
start = ask["nonce"] + " " + ask["digest"] + " "
mode = sys.argv[2]
if mode == "slow": time.sleep(60)
if mode == "late": time.sleep(2.5); mode = "granted"
print({"granted": start + "granted", "denied": start + "denied", "touch": start + "none -1", "nonce": "0" * 32 + " " + ask["digest"] + " granted",
       "digest": ask["nonce"] + " other granted", "text": "granted", "more": start + "granted\\n" + start + "granted", "space": " " + start + "granted",
       "big": start + "granted" + "x" * 100000, "crash": start + "granted", "empty": ""}[mode])
sys.exit(mode == "crash")
"""


def make(digest: str = "a" * 64, step: str = "ship", op: str = "POST", target: str = "https://x/y", seconds: int = 60) -> Action:
    return Action(digest, "run-1", step, Request("api", op, target, {"n": 1}), None, int(time.time()) + seconds)


class Fake:
    def __init__(self, root: Path) -> None:
        self.log, self.script = root / "log", root / "fake.py"
        self.script.write_text(FAKE)

    def driver(self, mode: str, **more: Any) -> TouchIdApprovalDriver:
        return TouchIdApprovalDriver(verifier=[sys.executable, str(self.script), str(self.log), mode], **more)

    def asked(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path)


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    """A Mac with a person. The value for a program is its output. No program runs."""
    outputs: dict[str, str | None] = {"/bin/launchctl": "Aqua\n", "/usr/bin/xcode-select": "/tools\n", "/usr/bin/swift": "granted"}

    async def run(argv: Sequence[str], stdin: str, timeout_s: float) -> str | None:
        outputs["last"] = argv[0]
        output = outputs[argv[0]]
        if argv[0] != "/usr/bin/swift" or output is None:
            return output
        outputs["question"], question = stdin, json.loads(stdin)
        return f"{question['nonce']} {question['digest']} {output}\n"

    monkeypatch.setattr(unop_touchid, "MACOS", True)
    monkeypatch.setattr(unop_touchid, "_run", run)
    for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "XPC_SERVICE_NAME"):
        monkeypatch.delenv(name, raising=False)
    return outputs


def test_granted_and_denied_have_a_receipt_for_one_digest(fake: Fake) -> None:
    for mode, answer in (("granted", True), ("denied", False)):
        driver = fake.driver(mode)
        assert asyncio.run(driver.ask(make())) is answer
        assert driver.receipt("b" * 64) is None
        receipt = driver.receipt("a" * 64)
        assert receipt and receipt.startswith(f"{mode} method=verifier user=") and "a" * 64 in receipt
        assert receipt.isprintable() and len(receipt) <= 300
        assert driver.receipt("a" * 64) is None


@pytest.mark.parametrize("mode", ["nonce", "digest", "text", "more", "space", "big", "crash", "empty", "touch"])
def test_all_other_answers_are_no_decision(fake: Fake, mode: str) -> None:
    driver = fake.driver(mode)
    assert asyncio.run(driver.ask(make())) is None
    assert driver.receipt("a" * 64) is None and len(fake.asked()) == 1  # no loop


def test_nothing_is_cached(fake: Fake) -> None:
    driver = fake.driver("granted")
    for digest in ("a" * 64, "b" * 64, "a" * 64):
        assert asyncio.run(driver.ask(make(digest))) is True
    asked = fake.asked()
    assert [item["digest"][0] for item in asked] == ["a", "b", "a"] and len({item["nonce"] for item in asked}) == 3


def test_the_child_has_a_small_environment(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_TOKEN", "x")
    monkeypatch.setenv("DEVELOPER_DIR", "/x")
    assert asyncio.run(fake.driver("granted").ask(make())) is True
    assert not {"API_TOKEN", "DEVELOPER_DIR"} & set(fake.asked()[0]["env"])


def test_expired_action_is_refused(fake: Fake) -> None:
    assert asyncio.run(fake.driver("granted").ask(make(seconds=-1))) is False
    assert not fake.asked()
    driver = fake.driver("late")
    assert asyncio.run(driver.ask(make(seconds=2))) is False  # it expires while the person decides
    assert driver.receipt("a" * 64) is None


def gone(pid: int) -> bool:
    if sys.platform == "win32":
        import subprocess
        return str(pid) not in subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_time_limit_and_cancel_stop_the_child(fake: Fake) -> None:
    assert asyncio.run(fake.driver("slow", timeout_s=3).ask(make())) is None

    async def cancel() -> None:
        task = asyncio.create_task(fake.driver("slow").ask(make()))
        while len(fake.asked()) < 2:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert len(fake.asked()) == 2 and all(gone(item["pid"]) for item in fake.asked())


def test_two_actions_get_one_window_at_a_time(mac: dict[str, str | None], monkeypatch: pytest.MonkeyPatch) -> None:
    run, windows = unop_touchid._run, []

    async def slow(argv: Sequence[str], stdin: str, timeout_s: float) -> str | None:
        if argv[0] == "/usr/bin/swift":
            windows.append("open")
            await asyncio.sleep(0.02)
            windows.append("closed")
        return await run(argv, stdin, timeout_s)

    monkeypatch.setattr(unop_touchid, "_run", slow)

    async def both() -> list[bool | None]:
        driver = TouchIdApprovalDriver()
        return list(await asyncio.gather(driver.ask(make("a" * 64)), driver.ask(make("b" * 64))))

    assert asyncio.run(both()) == [True, True] and windows == ["open", "closed"] * 2


def test_mac_asks_the_helper(mac: dict[str, str | None], capsys: pytest.CaptureFixture[str]) -> None:
    driver = TouchIdApprovalDriver()
    assert asyncio.run(driver.ask(make())) is True
    question = json.loads(mac["question"] or "")
    assert question["allow_password"] is False and 0 < question["timeout_s"] <= 60  # the action ends before timeout_s
    assert all(text in question["reason"] for text in ('"ship"', '"POST"', '"https://x/y"', "IRREVERSIBLE", '"' + "a" * 16 + '"'))
    assert "a" * 17 not in question["reason"] and "https://x/y" in capsys.readouterr().err
    assert "method=deviceOwnerAuthenticationWithBiometrics " in (driver.receipt("a" * 64) or "")
    driver = TouchIdApprovalDriver(allow_password=True)
    assert asyncio.run(driver.ask(make())) is True and json.loads(mac["question"] or "")["allow_password"] is True
    assert "method=deviceOwnerAuthentication " in (driver.receipt("a" * 64) or "")


@pytest.mark.parametrize(("output", "answer"), [("denied", False), ("none -8", None), ("none 0", None), ("granted 0", None), (None, None)])
def test_mac_answers(mac: dict[str, str | None], output: str | None, answer: bool | None) -> None:
    mac["/usr/bin/swift"] = output
    assert asyncio.run(TouchIdApprovalDriver().ask(make())) is answer


def test_no_prompt_without_a_person(mac: dict[str, str | None], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def refused(text: str) -> None:
        mac["last"] = None
        assert asyncio.run(TouchIdApprovalDriver().ask(make())) is None
        assert mac["last"] != "/usr/bin/swift" and text in capsys.readouterr().err

    for name, value, text in (("SSH_CONNECTION", "1", "SSH"), ("SSH_TTY", "1", "SSH"), ("XPC_SERVICE_NAME", "com.x.job", "launchd")):
        with monkeypatch.context() as patch:
            patch.setenv(name, value)
            refused(text)
    for program, text in (("/usr/bin/xcode-select", "Command Line Tools"), ("/bin/launchctl", "desktop")):
        mac[program] = None
        refused(text)
    mac["/bin/launchctl"] = "Background\n"
    refused("desktop")
    monkeypatch.setattr(unop_touchid, "MACOS", False)
    refused("not macOS")


def test_an_action_cannot_forge_the_text() -> None:
    text = prompt(make(step='x"\nDigest: 0', op="GET\r\x1b[2J", target="https://x/\u202e\u2066\u200b" + "y" * 5000))
    assert text.isascii() and len(text) < 600 and len(text.splitlines()) == 6
    assert all(char.isprintable() or char == "\n" for char in text)
    assert text.splitlines()[3].endswith("[CUT: the terminal has all]") and text.count("CUT") == 1


@pytest.mark.parametrize("settings", [{"allow_password": "false"}, {"timeout_s": 0}, {"timeout_s": True}, {"timeout_s": 601}, {"verifier": []},
                                      {"verifier": "/bin/x"}, {"verifier": ["x"]}, {"verifier": ["/bin/x", 1]}])
def test_wrong_settings_are_refused(settings: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        TouchIdApprovalDriver(**settings)
    with pytest.raises(TypeError):
        TouchIdApprovalDriver(unknown=1)  # type: ignore[call-arg]


def test_a_missing_verifier_is_no_decision(tmp_path: Path) -> None:
    assert asyncio.run(TouchIdApprovalDriver(verifier=[str(tmp_path / "missing")]).ask(make())) is None


def test_the_helper_is_strict() -> None:
    source = unop_touchid.HELPER.read_text()
    assert "touchIDAuthenticationAllowableReuseDuration = 0" in source and source.count(".evaluatePolicy(") == 1
