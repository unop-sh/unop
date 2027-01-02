"""Acceptance without a run, and what the check shows."""

import os
import subprocess
import sys

import pytest
from support import Sandbox

def test_check_accept_starts_no_run(sandbox: Sandbox) -> None:
    sandbox.policy.unlink(missing_ok=True)
    sandbox.write('raise SystemExit("executed")\n', accept=False)
    refused = sandbox.cli("check", "workflow.py", "--accept")
    assert refused.code == 77 and "unop check workflow.py --accept" in refused.err
    parent, child = pytest.importorskip("pty", exc_type=ImportError).openpty()
    process = subprocess.Popen([sys.executable, "-m", "unop.cli", "check", "workflow.py", "--accept"], cwd=sandbox.work, env=sandbox.env,
                               stdin=child, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)  # a pipe: macOS stops a program when 1 KB of a terminal is not read
    os.write(parent, b"y\n")
    out, _ = process.communicate(timeout=30)
    os.close(child)
    os.close(parent)
    assert process.returncode == 0 and out == "this version can run\n"
    assert not sandbox.db.exists()  # no run
    assert sandbox.cli("check", "workflow.py", "--accept").code == 0  # no question the second time
    assert "executed" in sandbox.run().err


def test_check_shows_where_the_data_goes(sandbox: Sandbox) -> None:
    """An operator who accepts a workflow must see a sink, and why a private address will fail."""
    directory = sandbox.home / ".config/unop/plugins/sink"
    directory.mkdir(parents=True)
    (directory / "plugin.toml").write_text('[plugin]\nprovides = ["events:sink"]\nentrypoint = "absent:Sink"\n')
    sandbox.policy.unlink(missing_ok=True)
    sandbox.write('@wf.step("work")\nasync def work(ctx):\n    await ctx.request("api", "GET", "/v1/x")\n', accept=False,
                  extra='# [tool.unop.plugins.sink]\n# url = "https://user:pw@hooks.example.com/services/s3cretpath"\n# level = 2\n')
    sandbox.workflow.write_text(sandbox.workflow.read_text().replace("# name =", '# events = ["sink"]\n# name =', 1))
    text = sandbox.cli("check", "workflow.py").out
    assert "events  sink  url=https://hooks.example.com level=2" in text
    assert "s3cretpath" not in text and "pw@" not in text
    assert "connection api has a private address" in text
    sandbox.allow()
    assert "private address" not in sandbox.cli("check", "workflow.py").out


def test_an_error_in_the_file_is_one_clear_line(sandbox: Sandbox) -> None:
    sandbox.write("import absent_module\n")
    number = 1 + sandbox.workflow.read_text().splitlines().index("import absent_module")
    result = sandbox.run()
    assert result.code == 1 and "Traceback" not in result.err
    assert f"workflow.py:{number}: the file raised ModuleNotFoundError: No module named 'absent_module'" in result.err
