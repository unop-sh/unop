import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from unop.contracts import Action, Request
from unop_fido2 import NAMESPACE, PROGRAM, Fido2ApprovalDriver, SshKeygen, check, environment
from unop_fido2.__main__ import main

pytestmark = pytest.mark.skipif(not os.access(PROGRAM, os.X_OK) or sys.platform == "win32", reason="needs ssh-keygen and POSIX")
DIGEST = "ab" * 32
ED, EC = "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com"


def text(data: bytes | str) -> bytes:
    data = data.encode() if isinstance(data, str) else data
    return len(data).to_bytes(4) + data


def mpint(number: int) -> bytes:
    return text(number.to_bytes(number.bit_length() // 8 + 1))


class Token:
    """A software copy of a security key. It signs as PROTOCOL.u2f says, with the flags of the test."""

    def __init__(self, seed: int = 1, kind: str = ED) -> None:
        self.kind = kind
        if kind == ED:
            self.edwards = ed25519.Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
            raw = self.edwards.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            self.blob = text(kind) + text(raw) + text("ssh:unop")
        else:
            self.curve = ec.derive_private_key(seed + 1, ec.SECP256R1())
            point = self.curve.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            self.blob = text(kind) + text("nistp256") + text(point) + text("ssh:unop")
        self.public = f"{kind} {base64.b64encode(self.blob).decode()}"

    def sign(self, message: str, flags: int = 1, namespace: str = NAMESPACE, shown: int | None = None, extra: bytes = b"") -> bytes:
        head = text(namespace) + text("") + text("sha512")
        data = b"SSHSIG" + head + text(hashlib.sha512(message.encode()).digest())
        tail = (7).to_bytes(4)
        signed = hashlib.sha256(b"ssh:unop").digest() + bytes([flags]) + tail + hashlib.sha256(data).digest()
        if self.kind == ED:
            raw = self.edwards.sign(signed)
        else:
            raw = b"".join(map(mpint, decode_dss_signature(self.curve.sign(signed, ec.ECDSA(hashes.SHA256())))))
        signature = text(self.kind) + text(raw) + bytes([flags if shown is None else shown]) + tail + extra
        return armor(b"SSHSIG\0\0\0\1" + text(self.blob) + head + text(signature))


def armor(blob: bytes) -> bytes:
    return b"-----BEGIN SSH SIGNATURE-----\n" + base64.encodebytes(blob) + b"-----END SSH SIGNATURE-----\n"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    folder = tmp_path / ".config/unop"
    folder.mkdir(parents=True, mode=0o700)
    allow(folder, Token())
    (folder / "fido2_key").write_text("handle")
    return folder


def allow(folder: Path, token: Token, options: str = f'namespaces="{NAMESPACE}" ', name: str = "alice") -> None:
    (folder / "allowed_signers").write_text(f"{name} {options}{token.public}\n")
    (folder / "allowed_signers").chmod(0o600)


def verify(signature: bytes, digest: str = DIGEST, pin: bool = False) -> str:
    return asyncio.run(check(digest, signature, SshKeygen(), pin))[0]


def program(folder: Path, body: str) -> str:
    """ssh-keygen with a different `sign`. All other work goes to the real program."""
    path = folder / "keygen"
    path.write_text(f'#!/bin/sh\nif [ "$2" != sign ]; then exec {PROGRAM} "$@"; fi\n{body}\n')
    path.chmod(0o700)
    return str(path)


def ask(folder: Path, signature: bytes, digest: str = DIGEST, seconds: float = 60) -> tuple[bool | None, str | None]:
    (folder / "out").write_bytes(signature)
    driver = Fido2ApprovalDriver(program=program(folder, f'cat > "{folder}/in"; cat "{folder}/out"'))
    answer = asyncio.run(driver.ask(action(digest, seconds)))
    assert driver.receipt("other") is None
    return answer, driver.receipt(digest)


def action(digest: str = DIGEST, seconds: float = 60) -> Action:
    return Action(digest, "run-1", "step", Request("api", "POST", "https://x/y", {}), None, int(time.time() + seconds))


@pytest.mark.parametrize("kind", [ED, EC])
def test_touch_approves_and_gives_a_receipt(home: Path, kind: str, capfd: pytest.CaptureFixture[str]) -> None:
    allow(home, Token(kind=kind))
    signature = Token(kind=kind).sign(DIGEST)
    answer, receipt = ask(home, signature)
    blob = base64.b64decode(b"".join(signature.splitlines()[1:-1]))
    assert (answer, receipt) == (True, f"principal=alice signature=sha256:{hashlib.sha256(blob).hexdigest()}")
    assert (home / "in").read_bytes() == DIGEST.encode()  # the exact signed bytes
    assert "https://x/y" in capfd.readouterr().err


@pytest.mark.parametrize("signature", [
    pytest.param(Token().sign("cd" * 32), id="changed digest"),
    pytest.param(Token(2).sign(DIGEST), id="unknown signer"),
    pytest.param(Token().sign(DIGEST, flags=0), id="no touch"),
    pytest.param(Token().sign(DIGEST, flags=4), id="PIN without touch"),
    pytest.param(Token().sign(DIGEST, flags=0, shown=1), id="false touch flag"),
    pytest.param(Token().sign(DIGEST, namespace="file"), id="wrong namespace"),
    pytest.param(Token().sign(DIGEST, extra=b"x"), id="extra data"),
    pytest.param(Token().sign(DIGEST) + b"x", id="data after the end"),
    pytest.param(Token().sign(DIGEST)[:200], id="cut"),
    pytest.param(b"", id="unsigned"),
    pytest.param(b"x" * 20_000, id="too large"),
])
def test_bad_signature_never_approves(home: Path, signature: bytes) -> None:
    assert ask(home, signature) == (None, None)


def test_each_cut_signature_is_a_clean_error() -> None:
    blob = base64.b64decode(b"".join(Token().sign(DIGEST).splitlines()[1:-1]))
    for size in range(1, len(blob)):
        with pytest.raises(ValueError):
            verify(armor(blob[:size]))


def test_real_ssh_keygen_accepts_no_touch_but_the_plugin_does_not(home: Path) -> None:
    """The reason for the parser. The signature is valid, only the flag is absent."""
    signature = Token().sign(DIGEST, flags=0)
    assert asyncio.run(SshKeygen().verify(DIGEST, signature)) == "alice"
    with pytest.raises(ValueError, match="touch"):
        verify(signature)


def test_pin_flag() -> None:
    assert verify(Token().sign(DIGEST, flags=5), pin=True) == "alice"
    with pytest.raises(ValueError, match="PIN"):
        verify(Token().sign(DIGEST), pin=True)


def test_software_key_is_refused(home: Path) -> None:
    key = home / "soft"
    subprocess.run([PROGRAM, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    (home / "allowed_signers").write_text(f"alice {key.with_suffix('.pub').read_text()}")
    signature = subprocess.run([PROGRAM, "-Y", "sign", "-f", str(key), "-n", NAMESPACE], input=DIGEST.encode(), capture_output=True,
                               check=True).stdout
    assert asyncio.run(SshKeygen().verify(DIGEST, signature)) == "alice"  # valid for OpenSSH
    with pytest.raises(ValueError, match="hardware"):
        verify(signature)
    assert asyncio.run(Fido2ApprovalDriver(key=str(key)).ask(action())) is None  # with the real `sign`


@pytest.mark.parametrize(("options", "name"), [('namespaces="git" ', "alice"), ('valid-before="20200101" ', "alice"), ("", "*"),
                                               ("cert-authority ", "alice")])
def test_allowed_signers_limits(home: Path, options: str, name: str) -> None:
    allow(home, Token(), options, name)
    with pytest.raises(ValueError, match="not valid"):
        verify(Token().sign(DIGEST))


def test_allowed_signers_must_be_safe(home: Path) -> None:
    good = Token().sign(DIGEST)
    for path, mode in ((home / "allowed_signers", 0o600), (home, 0o700), (home.parent, 0o700)):
        path.chmod(mode | 0o020)
        with pytest.raises(ValueError, match="not safe"):
            verify(good)
        path.chmod(mode)
    assert verify(good) == "alice"
    (home / "allowed_signers").unlink()
    assert ask(home, good) == (None, None)


def test_expired_before_and_after_the_touch(home: Path) -> None:
    assert ask(home, Token().sign(DIGEST), seconds=-1) == (None, None)
    assert not (home / "in").exists()  # no question
    (home / "out").write_bytes(Token().sign(DIGEST))
    driver = Fido2ApprovalDriver(program=program(home, f'sleep 2; cat "{home}/out"'))
    assert asyncio.run(driver.ask(action(seconds=1))) is None


def test_no_terminal_no_key_no_hardware(home: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    driver = Fido2ApprovalDriver(program=program(home, "exit 255"))
    assert asyncio.run(driver.ask(action())) is None
    assert "Connect the security key" in capfd.readouterr().err
    assert asyncio.run(Fido2ApprovalDriver(program="/no/ssh-keygen").ask(action())) is None
    assert asyncio.run(Fido2ApprovalDriver(key="/no/key").ask(action())) is None
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert ask(home, Token().sign(DIGEST)) == (None, None)


def test_cancel_and_timeout_stop_the_child(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(cancel: bool) -> None:
        driver = Fido2ApprovalDriver(program=program(home, f'trap "" TERM; echo $$ > "{home}/pid"; while :; do sleep 0.1; done'))
        task = asyncio.create_task(driver.ask(action()))
        while not ((home / "pid").exists() and (home / "pid").read_text().strip()):
            await asyncio.sleep(0.02)
        if cancel:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert task.cancelled()
        else:
            assert await task is None
        with pytest.raises(ProcessLookupError):
            os.kill(int((home / "pid").read_text()), 0)
        (home / "pid").unlink()

    asyncio.run(run(True))
    monkeypatch.setattr("unop_fido2.TOUCH_S", 1)
    asyncio.run(run(False))


def test_two_actions_ask_one_after_the_other(home: Path) -> None:
    async def run() -> list[bool | None]:
        driver = Fido2ApprovalDriver(program=program(home, f'mkdir "{home}/busy" || touch "{home}/overlap"; sleep 0.3; rmdir "{home}/busy"'))
        return await asyncio.gather(driver.ask(action("a")), driver.ask(action("b")))

    assert asyncio.run(run()) == [None, None] and not (home / "overlap").exists()


def test_custom_verifier_runs_after_the_touch_check(home: Path) -> None:
    class Mine:
        calls = 0

        async def verify(self, digest: str, signature: bytes) -> str | None:
            self.calls += 1
            return "bob\nroot" if self.calls == 2 else "bob"

    mine = Mine()
    driver = Fido2ApprovalDriver(verifier=mine, program=program(home, f'cat "{home}/out"'))
    (home / "out").write_bytes(Token().sign(DIGEST, flags=0))
    assert asyncio.run(driver.ask(action())) is None and mine.calls == 0
    (home / "out").write_bytes(Token().sign(DIGEST))
    assert asyncio.run(driver.ask(action())) is True and (driver.receipt(DIGEST) or "").startswith("principal=bob ")
    assert asyncio.run(driver.ask(action())) is None and driver.receipt(DIGEST) is None  # not a name


def test_settings_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for wrong in ({"key": "-x"}, {"allowed_signers": "signers"}, {"program": "ssh-keygen"}, {"verifier": "mock"}):
        with pytest.raises(ValueError):
            Fido2ApprovalDriver(**wrong)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Fido2ApprovalDriver(unknown=1)  # type: ignore[call-arg]
    for name in ("SSH_SK_PROVIDER", "SSH_SK_HELPER", "SSH_ASKPASS", "SSH_AUTH_SOCK"):
        monkeypatch.setenv(name, "/evil")
    assert "/evil" not in environment(None).values() and environment("/lib/x.so")["SSH_SK_PROVIDER"] == "/lib/x.so"


def cli(monkeypatch: pytest.MonkeyPatch, *args: str, answer: bool | None = True) -> int:
    monkeypatch.setattr("unop_fido2.__main__.confirm", lambda question: answer)
    monkeypatch.setattr("sys.argv", ["unop_fido2", *args])
    return main()


def test_verify_command(home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    (home / "sig").write_bytes(Token().sign(DIGEST))
    assert cli(monkeypatch, "verify", DIGEST, str(home / "sig")) == 0
    assert re.fullmatch(r"principal alice\nsignature sha256:[0-9a-f]{64}\n", capsys.readouterr().out)
    assert cli(monkeypatch, "verify", "cd" * 32, str(home / "sig")) == 1
    assert cli(monkeypatch, "verify", DIGEST, str(home / "none")) == 1
    assert capsys.readouterr().out == ""


def test_enroll_makes_a_key_and_only_adds_a_line(home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    allowed, maker, new = home / "allowed_signers", home / "maker", Token(3)
    old = allowed.read_text().rstrip("\n")
    allowed.write_text(old)  # no newline at the end
    maker.write_text(f'#!/bin/sh\necho "$@" > "{home}/args"\necho handle > "$4"\necho "{new.public} unop" > "$4.pub"\n')
    maker.chmod(0o700)
    make = ["enroll", "--principal", "bob", "--program", str(maker), "--resident", "--pin", "--key"]
    assert cli(monkeypatch, *make, str(home / "fido2_key")) == 1  # the file exists
    assert (home / "fido2_key").read_text() == "handle" and not (home / "args").exists()
    home.chmod(0o770)
    assert cli(monkeypatch, *make, str(home / "new")) == 1 and not (home / "args").exists()  # not safe: no key is made
    home.chmod(0o700)
    assert cli(monkeypatch, *make, str(home / "new"), answer=None) == 1 and allowed.read_text() == old
    assert (home / "args").read_text().split() == ["-t", "ed25519-sk", "-f", str(home / "new"), "-C", "unop", "-O",
                                                   "application=ssh:unop", "-O", "resident", "-O", "verify-required"]
    add = ["enroll", "--principal", "bob", "--public-key", str(home / "new.pub")]
    assert cli(monkeypatch, *add) == 0
    assert allowed.read_text() == f'{old}\nbob namespaces="{NAMESPACE}" {new.public}\n'
    assert verify(new.sign(DIGEST)) == "bob" and verify(Token().sign(DIGEST)) == "alice"
    assert cli(monkeypatch, *add) == 1  # the same key again
    assert cli(monkeypatch, "enroll", "--principal", "*", "--public-key", str(home / "new.pub")) == 1
    (home / "soft.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA== x\n")
    assert cli(monkeypatch, "enroll", "--principal", "eve", "--public-key", str(home / "soft.pub")) == 1
    allowed.chmod(0o666)
    (home / "third.pub").write_text(Token(4).public)
    assert cli(monkeypatch, "enroll", "--principal", "eve", "--public-key", str(home / "third.pub")) == 1
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    allowed.chmod(0o600)
    assert cli(monkeypatch, "enroll", "--principal", "eve", "--public-key", str(home / "third.pub")) == 1
    assert allowed.read_text().count("\n") == 2


WORKFLOW = '''# /// script
# [tool.unop]
# name = "fido2-test"
# tools = ["ship"]
# ///
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall
class Model:
    def spec(self, model): return RunnerSpec("m", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        return AgentDone([await invoke(ToolCall("1", "ship", {"n": "1"}))], "m", {})
wf = Workflow(runner=Model())
@wf.tool(irreversible=True)
async def ship(tool, n: str): return "shipped " + n
@wf.step("go")
async def go(ctx): return await ctx.agent.run("go", output_type=list, tools=["ship"])
'''


def test_unop_run_waits_without_a_terminal_and_continues_after_a_touch(tmp_path: Path, home: Path) -> None:
    """A real run. The signer of the pseudo-terminal part is the software copy of the key."""
    import pty

    signer = home / "signer.py"
    signer.write_text(f"import sys\nsys.path[:0] = {[*sys.path, str(Path(__file__).parent)]!r}\nfrom test_fido2 import Token\n"
                      "sys.stdout.buffer.write(Token().sign(sys.stdin.read()))\n")
    plugin = home / "plugins/fido2"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["approval:fido2"]\nentrypoint = "unop_fido2:Fido2ApprovalDriver"\n')
    (home / "policy.toml").write_text('approval = "fido2"\ntools = ["ship"]\n[plugins.fido2]\n'
                                      f'program = "{program(home, f"exec {sys.executable} {signer}")}"\n')
    (tmp_path / "workflow.py").write_text(WORKFLOW)
    env = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}

    def unop(*args: str, stdin: int = subprocess.DEVNULL) -> tuple[int, dict[str, object]]:
        done = subprocess.run([sys.executable, "-m", "unop.cli", *args, "--json"], cwd=tmp_path, stdin=stdin, text=True, env=env,
                              capture_output=True, timeout=60)
        return done.returncode, json.loads(done.stdout)

    code, run = unop("run", "workflow.py")
    assert (code, run["state"]) == (75, "WAITING_APPROVAL")
    master, slave = pty.openpty()
    try:
        code, result = unop("resume", str(run["run_id"]), stdin=slave)
    finally:
        os.close(master)
        os.close(slave)
    assert (code, result["state"], result["output"]) == (0, "SUCCEEDED", ["shipped 1"])
