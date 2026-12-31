"""Locks, the end of a process tree, and the remote drives of Windows. The mocks replace only the Windows functions."""

import ctypes
import os
import signal
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path

import pytest
from unop import hooks, journal, locks, policy, system

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")


def test_a_lock_has_one_owner(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    with open(path, "a") as first, open(path, "a") as second:
        assert locks.acquire(first) and not locks.acquire(second, wait=False)
        locks.release(first)
        assert locks.acquire(second, wait=False)


def test_a_lock_keeps_the_position_and_the_data(tmp_path: Path) -> None:
    path = tmp_path / "data"
    path.write_text("hello")
    with open(path, "r+") as file:
        locks.acquire(file)
        assert file.read() == "hello" and path.read_text() == "hello"
        locks.release(file)
    assert path.stat().st_size == 5


HOLD = "import sys, time; from pathlib import Path; from unop import locks\nwith locks.held(Path(sys.argv[1])): print('held', flush=True); time.sleep(60)"


def test_the_end_of_a_process_releases_its_lock(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    child = subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdout=subprocess.PIPE, text=True)
    assert child.stdout and child.stdout.readline() == "held\n"
    with open(path, "a") as file:
        assert not locks.acquire(file, wait=False)
        child.kill()
        child.wait()
        child.stdout.close()
        assert locks.acquire(file)


TREE = """
import subprocess, sys, time
inner = subprocess.Popen([sys.executable, "-c", "import time, sys\\nwhile True: open(sys.argv[1], 'a').write('x'); time.sleep(0.05)", sys.argv[1]])
print("ready", flush=True)
time.sleep(60)
"""


def test_stop_tree_stops_the_children_too(tmp_path: Path) -> None:
    mark = tmp_path / "mark"
    child = subprocess.Popen([sys.executable, "-c", TREE, str(mark)], stdout=subprocess.PIPE, text=True, **system.GROUP)
    assert child.stdout and child.stdout.readline() == "ready\n"
    while not mark.exists():
        time.sleep(0.02)
    system.stop_tree(child.pid)
    child.wait(10)
    child.stdout.close()
    time.sleep(0.3)
    size = mark.stat().st_size
    time.sleep(0.5)
    assert mark.stat().st_size == size
    system.stop_tree(child.pid)  # a process that ended is not an error



def test_a_hook_timeout_uses_stop_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    stopped: list[int] = []
    real = system.stop_tree
    monkeypatch.setattr(system, "stop_tree", lambda pid: (stopped.append(pid), real(pid)))
    with pytest.raises(TimeoutError):
        asyncio.run(hooks._execute([sys.executable, "-c", "import time; time.sleep(60)"], {}, tmp_path, 1))
    assert len(stopped) == 1


# The Windows branches, on each system.

@pytest.mark.parametrize("path, kind, remote", [
    ("C:\\work", 3, False), ("Z:\\work", 4, True), ("\\\\server\\share\\work", 3, True), ("\\\\?\\UNC\\server\\share", 3, True),
    ("\\\\?\\C:\\work", 3, False), ("\\\\?\\Z:\\work", 4, True)])
def test_a_remote_drive_of_windows(monkeypatch: pytest.MonkeyPatch, path: str, kind: int, remote: bool) -> None:
    asked: list[str] = []
    kernel = types.SimpleNamespace(GetDriveTypeW=lambda root: asked.append(root) or kind)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=kernel), raising=False)
    assert journal._is_remote_drive(path) is remote
    assert all(len(root) == 3 and root.endswith(":\\") for root in asked)


def _as_windows(tmp_path: Path, code: str) -> str:
    """Import the module with the Windows branches, in a new process with a false msvcrt."""
    (tmp_path / "false_msvcrt.py").write_text(textwrap.dedent("""
        import os
        LK_NBLCK, LK_UNLCK = 2, 0
        calls, busy = [], 0
        def locking(fd, mode, size):
            global busy
            calls.append((mode, size, os.lseek(fd, 0, os.SEEK_CUR)))
            if mode == LK_NBLCK and busy:
                busy -= 1
                raise PermissionError(13, "busy")
        """))
    done = subprocess.run([sys.executable, "-c", "import signal, sys, os, subprocess\nfrom pathlib import Path\nimport ctypes, tempfile, contextlib, importlib.util, false_msvcrt\nsys.modules['msvcrt'] = false_msvcrt\n"
                           "def load(name):\n    sys.platform = 'win32'\n    spec = importlib.util.spec_from_file_location(name, Path(sys.argv[1], name + '.py'))\n"
                           "    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module\n" + textwrap.dedent(code),
                           str(Path(locks.__file__).parent), str(tmp_path / "file")], cwd=tmp_path, env=os.environ | {"PYTHONPATH": str(tmp_path)}, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


@posix
def test_the_windows_lock_waits_and_uses_a_byte_after_the_data(tmp_path: Path) -> None:
    out = _as_windows(tmp_path, """
        import msvcrt
        locks = load("locks")
        with open(sys.argv[2], "w+") as file:
            msvcrt.busy = 1
            assert locks.acquire(file, wait=False) is False
            msvcrt.busy = 3
            assert locks.acquire(file) is True
            locks.release(file)
            assert file.tell() == 0
        print([mode for mode, _, _ in msvcrt.calls], {place for _, _, place in msvcrt.calls} == {1 << 30})
        """)
    assert out == "[2, 2, 2, 2, 2, 0] True\n"


@posix
def test_the_windows_process_tree(tmp_path: Path) -> None:
    out = _as_windows(tmp_path, """
        signal.CTRL_BREAK_EVENT = 1
        killed, ran = [], []
        os.kill = lambda pid, number: killed.append((pid, number))
        os.getlogin = lambda: "ann"
        system = load("system")
        system.subprocess = type("S", (), {"run": staticmethod(lambda argv, **_: ran.append(argv))})
        system.stop_tree(7)
        system.stop_tree(8, force=False)
        assert not hasattr(system, "killpg")
        print(system.GROUP, system.user(), ran[0][1:], ran[0][0].endswith("taskkill.exe"), killed, system.policy_file().parts[-2:])
        """)
    assert out == "{'creationflags': 512} user:ann ['/T', '/F', '/PID', '7'] True [(8, 1)] ('unop', 'policy.toml')\n"


@posix
def test_the_posix_paths() -> None:
    assert system.GROUP == {"start_new_session": True} and system.user() == f"uid:{os.getuid()}"
    assert policy.operator_policy_paths()[1] == Path("/etc/unop/policy.toml") and signal.SIGKILL


@windows
def test_the_real_windows_functions(tmp_path: Path) -> None:
    assert not journal.is_network_filesystem(tmp_path) and system.user().startswith("user:")
    journal.Journal(tmp_path / ".runtime").close()
