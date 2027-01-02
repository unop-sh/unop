"""The view Plugins & Guardrails in a real browser, with the real daemon and the real studio: an admin switches, a viewer only looks."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("unop_access")
pytest.importorskip("unop_studio")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))

from test_guard import NAME, TOKENS, Guard  # noqa: E402


@pytest.mark.parametrize("program", ["unop_daemon.server", "unop_studio"])
def test_the_view(tmp_path: Path, program: str) -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    box = Guard(tmp_path)
    plugin = box.config / "plugins/mine"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["connection:smtp"]\nentrypoint = "my_mail:CustomMail"\n')
    box.policy.write_text(box.policy.read_text() + '\n[plugin_overrides]\n"connection:smtp" = "my_mail:CustomMail"\n')
    box.program = program
    box.start()
    try:
        result = subprocess.run([node, HERE / "guard.mjs"], capture_output=True, text=True, timeout=240, env=os.environ | {
            "UNOP_URL": f"http://127.0.0.1:{box.port}", "ADMIN_TOKEN": TOKENS["alice"], "VIEWER_TOKEN": TOKENS["vera"], "WORKFLOW": NAME, "SHOT": program.split(".")[0].replace("_", "-")})
    finally:
        box.stop()
    if result.returncode == 77:
        pytest.skip(result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (box.folder / "config.toml").read_text().startswith("# The settings of the workflow\n") and "connection:redis" not in (box.folder / "config.toml").read_text()
