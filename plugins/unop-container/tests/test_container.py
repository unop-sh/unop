"""A real box. The tests need docker or podman, and the image unop-worker. UNOP_TEST_CONTAINER selects the program."""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import Box
from unop_container import ContainerExecutor

PROGRAM = os.environ.get("UNOP_TEST_CONTAINER") or shutil.which("docker") or shutil.which("podman") or ""
HEAD = '''# /// script
# requires-python = ">=3.12"
# [tool.unop]
# name = "probe"
# ///
import os, socket, subprocess, sys
from pathlib import Path
from unop import Workflow
wf = Workflow()
'''


def ready() -> bool:
    return bool(PROGRAM) and subprocess.run([PROGRAM, "image", "inspect", "unop-worker"], capture_output=True).returncode == 0


real = pytest.mark.skipif(not ready(), reason="docker or podman with the image unop-worker is not ready")


def box(tmp_path: Path, **options: Any) -> list[str]:
    (tmp_path / "w/.git").mkdir(parents=True)
    (tmp_path / "w/.env").touch()
    script = tmp_path / "program"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    where = Box("unop-1", ("-m", "unop.worker"), [tmp_path / "w"], [tmp_path / "w/.git", tmp_path / "w/.env"], tmp_path / "w/out", tmp_path / "unop")
    return list(ContainerExecutor(program=str(script), **options).start(where))


def test_the_command_closes_the_box(tmp_path: Path) -> None:
    command = box(tmp_path)
    text = " ".join(command)
    for part in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--pull never", "--pids-limit 128",
                 f"--user {os.getuid()}:{os.getgid()}", f"source={tmp_path}/w,target={tmp_path}/w,readonly", f"--tmpfs {tmp_path}/w/.git:ro",
                 f"source=/dev/null,target={tmp_path}/w/.env,readonly", "target=/opt/unop/unop,readonly"):
        assert part in text, part
    writable = [part for part in command if part.startswith("type=bind") and not part.endswith(",readonly")]
    assert writable == [f"type=bind,source={tmp_path}/w/out,target={tmp_path}/w/out"]
    assert command[-3:] == ["unop-worker", "-m", "unop.worker"] and "/var/run" not in text


def test_a_path_cannot_add_an_option(tmp_path: Path) -> None:
    folder = tmp_path / "a,readonly=false"
    folder.mkdir()
    with pytest.raises(ValueError, match="comma"):
        box(folder)


def test_an_absent_image_gives_the_command(tmp_path: Path) -> None:
    script = tmp_path / "docker"
    script.write_text("#!/bin/sh\necho 'Error: No such image: unop-worker' >&2\nexit 1\n")
    script.chmod(0o755)
    with pytest.raises(RuntimeError, match=r"docker build -t unop-worker -$"):
        ContainerExecutor(program=str(script)).start(Box("a", (), [], [], tmp_path, tmp_path))


@pytest.fixture
def work(tmp_path: Path) -> Iterator[Path]:
    home = tmp_path / "home"
    (home / ".config/unop").mkdir(parents=True)
    (home / ".config/unop/policy.toml").write_text(f'[plugins.container]\nprogram = "{PROGRAM}"\n')
    (tmp_path / "w").mkdir()
    yield tmp_path / "w"


def run(work: Path, body: str, *more: str, config: str = "") -> Any:
    (work / "probe.py").write_text(HEAD + body)
    if config:
        (work / "config.toml").write_text(config)
    home = work.parent / "home"
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "SECRET_OF_THE_HOST": "s3cret-value", "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "")}
    accept = ("import sys; from pathlib import Path; from unop import policy; from unop.manifest import load\n"
              "m = load(Path('probe.py')); policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest, True))")
    subprocess.run([sys.executable, "-c", accept], cwd=work, env=env, check=True)
    if PROGRAM.endswith("podman"):  # the images of the user are below the real HOME
        env["CONTAINERS_STORAGE_CONF"] = os.environ.get("CONTAINERS_STORAGE_CONF", "")
    done = subprocess.run([sys.executable, "-m", "unop.cli", "run", "probe.py", "--isolate", "--json", *more], cwd=work, env=env, capture_output=True, text=True, timeout=120)
    assert done.stdout, done.stderr
    return json.loads(done.stdout) | {"stderr": done.stderr}


@real
def test_the_code_finds_no_network_no_secret_and_no_neighbor(work: Path) -> None:
    (work / "neighbor.txt").write_text("private")
    (work.parent / "outside.txt").write_text("private")
    result = run(work, f'''
def attempt(action):
    try: return str(action())
    except BaseException as error: return type(error).__name__

@wf.step("probe")
async def probe(ctx) -> dict:
    here = Path(__file__).parent
    return {{
        "connect": attempt(lambda: socket.create_connection(("1.1.1.1", 53), 2)),
        "name": attempt(lambda: socket.getaddrinfo("example.com", 80)),
        "secret": os.environ.get("SECRET_OF_THE_HOST"),
        "neighbor": attempt(lambda: (here / "neighbor.txt").read_text()),
        "outside": attempt(lambda: Path("{work.parent}/outside.txt").read_text()),
        "journal": attempt(lambda: list((here / ".runtime").iterdir())),
        "change": attempt(lambda: Path(__file__).write_text("x")),
        "root": attempt(lambda: Path("/etc/x").write_text("x")),
        "package": attempt(lambda: Path("/opt/unop/unop/x").write_text("x")),
        "docker": attempt(lambda: os.stat("/var/run/docker.sock")),
        "uid": os.getuid(), "caps": [line.split()[1] for line in open("/proc/self/status") if line.startswith("CapEff")][0],
        "interfaces": sorted(name for _, name in socket.if_nameindex()),
        "output": attempt(lambda: ctx.output_path("made.txt").write_text("ok")),
    }}
''')
    assert result["state"] == "SUCCEEDED", result
    found = result["output"]
    assert found.pop("connect") in ("OSError", "TimeoutError") and found.pop("name") == "gaierror"
    assert found == {"secret": None, "neighbor": "FileNotFoundError", "outside": "FileNotFoundError", "journal": "FileNotFoundError", "change": "OSError",
                     "root": "OSError", "package": "OSError", "docker": "FileNotFoundError", "uid": os.getuid(), "caps": "0" * 16,
                     "interfaces": ["lo"], "output": "2"}
    [made] = work.glob("outputs/*/made.txt")
    assert made.read_text() == "ok" and made.stat().st_uid == os.getuid()


@real
def test_a_workflow_directory_hides_names_with_a_dot(work: Path) -> None:
    (work / ".env").write_text("KEY=s3cret")
    (work / ".git").mkdir()
    (work / ".git/config").write_text("s3cret")
    (work / "helper.py").write_text("VALUE = 5\n")
    result = run(work, '''
from helper import VALUE
@wf.step("probe")
async def probe(ctx) -> list:
    here = Path(__file__).parent
    return [VALUE, (here / ".env").read_text(), os.listdir(here / ".git"), os.access(here / ".runtime/journal.db", os.R_OK)]
''', config='[workflow]\nname = "probe"\n')
    assert result.get("output") == [5, "", [], False], result


@real
@pytest.mark.parametrize("body", ["b = []\n    while True: b.append(bytearray(10**7))", "while True: pass"])
def test_limits_end_code_that_takes_too_much(work: Path, body: str) -> None:
    started = time.monotonic()
    (work / "config.toml").write_text('[workflow]\nname = "probe"\n[budget]\nmax_seconds = 5\n')
    try:
        result = run(work, f'@wf.step("probe")\nasync def probe(ctx):\n    {body}\n')
        assert result["state"] == "FAILED"
    except AssertionError as error:
        assert "stopped (exit code 137)" in str(error)  # out of memory: the run can resume
    assert time.monotonic() - started < 40
    left = subprocess.run([PROGRAM, "ps", "-a", "--filter", "name=unop-", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split()
    assert not [name for name in left if len(name) == 17], left
