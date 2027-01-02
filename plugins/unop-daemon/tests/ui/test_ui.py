"""The page in a real browser, with a stub of the API. The test skips if this computer has no Node 22 or no Chrome."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent


def test_page_in_a_browser() -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    with subprocess.Popen([sys.executable, HERE / "stub.py", "0"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as stub:
        try:
            assert stub.stdout
            result = subprocess.run([node, HERE / "page.mjs"], capture_output=True, text=True, timeout=120,
                                    env=os.environ | {"UNOP_URL": f"http://127.0.0.1:{int(stub.stdout.readline())}"})
        finally:
            stub.kill()
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stderr
