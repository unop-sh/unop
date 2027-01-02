"""The tab "Sessions" of the daemon page and of the hub page in a real browser. The test skips if this computer has no Node 22 or no Chrome."""

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("unop_access")


@pytest.mark.parametrize(("module", "name"), [("unop_daemon.server", "daemon"), ("unop_hub", "hub")])
def test_the_sessions_in_a_browser(tmp_path: Path, module: str, name: str) -> None:
    pytest.importorskip(module.partition(".")[0])
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    config = tmp_path / ".config/unop"
    config.mkdir(parents=True)
    (config / f"{name}.toml").write_text('[users.alice]\ntoken_ref = "env://ALICE"\nrole = "viewer"\n[users.bob]\ntoken_ref = "env://BOB"\nrole = "operator"\n')
    tokens = {user: f"{user}-0123456789-0123456789-0123456789" for user in ("ALICE", "BOB")}
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), **tokens}
    with subprocess.Popen([sys.executable, "-m", module, "--port", "0"], env=env, cwd=tmp_path, text=True, stderr=subprocess.PIPE) as server:
        try:
            assert server.stderr
            line = server.stderr.readline()
            assert "http://127.0.0.1:" in line, line + server.stderr.read()
            threading.Thread(target=server.stderr.read, daemon=True).start()
            result = subprocess.run([node, Path(__file__).parent / "sessions.mjs"], capture_output=True, text=True, timeout=120, env=os.environ | tokens | {
                "UNOP_URL": line.split()[1].removesuffix("/login"), "ADMIN": (config / f"{name}.token").read_text().strip()})
        finally:
            server.terminate()
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
