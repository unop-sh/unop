"""The plan shows the literal parts of a path behind a variable, thus narrow rules match and a wide rule hides nothing."""

import json
from pathlib import Path

import pytest

from unop.cli import main

FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop"]
# [tool.unop]
# name = "paths"
# [tool.unop.connections.api]
# base_url = "https://api.example.com"
# methods = ["GET"]
# paths = ["/c/*/memory", "/c/*/shards/*", "/plain", "/c/prod/other"]
# ///
from unop import Workflow

wf = Workflow()

@wf.step("read")
async def read(ctx, c, s) -> None:
    await ctx.request("api", "GET", PATH)
'''


@pytest.mark.parametrize("code, shown, gate", [
    ('f"/c/{c}/memory"', "/c/.../memory", "allow"),
    ('"/c/" + c + "/memory"', "/c/.../memory", "allow"),
    ('f"/c/{c}/shards/{s}"', "/c/.../shards/...", "allow"),
    ('"/pl" "ain"', "/plain", "allow"),
    ('"/pl" + "ain"', "/plain", "allow"),
    ('f"/plain"', "/plain", "allow"),
    ('f"/c/{c}/flush"', "/c/.../flush", "unknown"),
    ('f"/c/{c}/other"', "/c/.../other", "unknown"),  # permitted only for one value
    ('"/%s/memory" % c', "...", "unknown"),
    ("c", "...", "unknown"),
    ('"/c/" + "x/flush"', "/c/x/flush", "deny"),
])
def test_the_plan_reads_the_full_path(code: str, shown: str, gate: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "flow.py").write_text(FLOW.replace("PATH", code))
    main(["check", str(tmp_path / "flow.py"), "--json"])
    request, = json.loads(capsys.readouterr().out)["requests"]
    assert (request["target"], request["gate"]) == (f"https://api.example.com{shown}", gate)


def plan(folder: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> str:
    main(["check", str(folder / "workflow.py"), *flags])
    return capsys.readouterr().out


def test_the_plan_names_the_plugin_that_gives_a_secret(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    keep = '# secret_ref = "vault://secret/data/api#token"\n# [tool.unop.plugins.vault]\n# allow_private_network = true\n# mount = "kv"\n# ///\nfrom'
    (tmp_path / "workflow.py").write_text(FLOW.replace("PATH", '"/plain"').replace("# ///\nfrom", keep))
    assert json.loads(plan(tmp_path, capsys, "--json"))["plugins"] == [{"seam": "secret", "name": "vault", "settings": {"mount": "kv"}}]
    assert "  secret  vault  mount=kv" in plan(tmp_path, capsys)
    for own in ("env://TOKEN", "file:///token", "oauth://mail"):  # core reads these itself
        (tmp_path / "workflow.py").write_text(FLOW.replace("PATH", '"/plain"').replace("# ///\nfrom", f'# secret_ref = "{own}"\n# ///\nfrom'))
        assert json.loads(plan(tmp_path, capsys, "--json"))["plugins"] == []


def test_the_plan_names_each_local_module_that_no_digest_covers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = FLOW.replace("PATH", '"/plain"').replace("from unop import Workflow", "import json, helper.deep\nfrom unop import Workflow\nfrom pack.inner import x\ntry:\n    import absent\nexcept ImportError:\n    pass")
    (tmp_path / "workflow.py").write_text(code + "    import late\n")
    assert "digest" not in " ".join(json.loads(plan(tmp_path, capsys, "--json"))["warnings"])
    for name in ("helper.py", "late.py", "unused.py", "pack/inner.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("raise RuntimeError('the plan never executes a module')")
    [warning] = [text for text in json.loads(plan(tmp_path, capsys, "--json"))["warnings"] if "digest" in text]
    assert "imports helper.py, late.py, pack/" in warning and "unused" not in warning and warning in plan(tmp_path, capsys)
