"""The file cascade, the containment of paths, the panels, and static rules of the shared files."""

import gzip
import re
import shutil
import subprocess
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from pydantic import ValidationError
from unop_ui.assets import SHARED, AssetError, Assets, File, Panel

ROOT = Path(__file__).parents[2]
PAGES = [SHARED, ROOT / "unop-daemon/unop_daemon/ui", ROOT / "unop-hub/unop_hub/ui"]
SCRIPTS = [*(file for root in PAGES for file in root.glob("*.js")), ROOT / "unop-site/unop_site/ui/app.js"]


@pytest.fixture
def package(tmp_path: Path) -> Path:
    (tmp_path / "package").mkdir()
    (tmp_path / "package/index.html").write_text("package")
    (tmp_path / "mine/fonts").mkdir(parents=True)
    (tmp_path / "private.css").write_text("private")
    return tmp_path / "package"


def test_the_first_directory_wins(package: Path, tmp_path: Path) -> None:
    plain, mine = Assets(package), tmp_path / "mine"
    assert plain.read("index.html").data == b"package" and b"--accent" in plain.read("tokens.css").data
    (mine / "theme.css").write_text(":root { --accent: red; }")
    (mine / "fonts/a.woff2").write_bytes(b"font")
    themed = Assets(package, ui_dir="mine", base=tmp_path)
    assert themed.read("theme.css").data == b":root { --accent: red; }" and themed.read("theme.css").type == "text/css; charset=utf-8"
    assert themed.read("index.html").data == b"package" and themed.read("fonts/a.woff2").data == b"font"
    (mine / "index.html").write_text("mine")  # a change needs no restart
    assert themed.read("index.html").data == b"mine"
    assert "--" not in re.sub(r"/\*.*?\*/", "", plain.read("theme.css").data.decode(), flags=re.S)  # the default theme changes nothing


def test_a_text_file_is_smaller_on_the_network() -> None:
    file = File(b"a { color: red }" * 99, "text/css; charset=utf-8")
    for accept in ("gzip, deflate, br", "br;q=1.0, GZIP; q=0.5"):
        data, headers = file.coded(accept)
        assert gzip.decompress(data) == file.data and len(data) < 99 and headers["Content-Encoding"] == "gzip"
    for accept in (None, "", "identity", "gzip;q=0", "gzip; q=0.0", "xgzip"):
        assert file.coded(accept) == (file.data, {"Vary": "Accept-Encoding"})
    assert File(b"font", "font/woff2").coded("gzip") == (b"font", {})


@pytest.mark.parametrize("name", ["../private.css", "a/../../private.css", "/etc/passwd", "..", ".", "", "%2e%2e/private.css", "..\\private.css",
                                  ".env", ".hidden/a.css", "notes.txt", "server.py", "index.html\n", "a//b.css", "index.html/", "\0.css"])
def test_a_name_cannot_leave_the_directory(package: Path, tmp_path: Path, name: str) -> None:
    (tmp_path / "mine/.env").write_text("x")
    (tmp_path / "mine/notes.txt").write_text("x")
    with pytest.raises(LookupError):
        Assets(package, ui_dir="mine", base=tmp_path).read(name)


def test_a_symlink_cannot_leave_the_directory(package: Path, tmp_path: Path) -> None:
    mine = tmp_path / "mine"
    (mine / "real.css").write_text("real")
    (mine / "inside.css").symlink_to("real.css")
    assets = Assets(package, ui_dir="mine", base=tmp_path)
    assert assets.read("inside.css").data == b"real"
    (mine / "late.css").symlink_to(tmp_path / "private.css")  # made after the start
    with pytest.raises(LookupError):
        assets.read("late.css")
    with pytest.raises(AssetError, match="late.css"):  # present at the start
        Assets(package, ui_dir="mine", base=tmp_path)


def test_a_missing_directory_stops_the_start(package: Path, tmp_path: Path) -> None:
    with pytest.raises(AssetError):
        Assets(package, ui_dir="absent", base=tmp_path)
    with pytest.raises(AssetError):  # no panel.js
        Assets(package, panels={"demo": Panel(title="Demo", dir="mine")}, base=tmp_path)


def test_panels(package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "mine/panel.js").write_text("export default 1")
    panel = Panel(title="Demo", dir="mine", actions=["pause"])
    assets = Assets(package, panels={"demo": panel}, base=tmp_path)
    assert assets.describe() == [{"name": "demo", "title": "Demo", "actions": ["pause"]}]
    assert assets.read_panel("demo/panel.js").data == b"export default 1"
    for name in ("demo/../private.css", "other/panel.js", "demo", "demo/", "../private.css"):
        with pytest.raises(LookupError):
            assets.read_panel(name)
    with pytest.raises(ValidationError):
        Panel(title="Demo", dir="mine", actions=["format-disk"])  # type: ignore[list-item]
    point = EntryPoint("ui:pack", "test_pack:panel", "unop.plugins")
    monkeypatch.setattr("unop_ui.assets.load", lambda name: (lambda: tmp_path / "mine") if name == point.name else None)
    assert Assets(package, panels={"pack": Panel(title="Pack")}).read_panel("pack/panel.js").type.startswith("text/javascript")


def test_scripts_make_no_markup_and_contact_no_other_server() -> None:
    assert len(SCRIPTS) == 12
    for file in [*SCRIPTS, *(file for root in PAGES for file in [*root.glob("*.css"), *root.glob("*.html")])]:
        source = file.read_text().replace("http://www.w3.org/2000/svg", "")  # the name of SVG is no request
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|DOMParser|\.style\b", source), file
        assert not re.search(r"https?://|\burl\(|@import", source), file
        if file.suffix == ".html":
            assert not re.search(r"<style|\sstyle=|\son\w+=|<script(?![^>]*\ssrc=)", source), file
            assert source.index("/tokens.css") < source.index("/style.css") < source.index("/theme.css"), file


def test_each_id_that_a_script_uses_exists() -> None:
    kit = "".join((SHARED / name).read_text() for name in ("kit.js", "run.js"))
    for root in PAGES[1:]:
        used = set(re.findall(r'(?:\$|draw)\("([\w-]+)"', kit + (root / "app.js").read_text()))
        known = set(re.findall(r'\bid(?:=|: )"([\w-]+)"', kit + (root / "app.js").read_text() + (root / "index.html").read_text()))
        assert used <= known, used - known


def test_the_style_uses_the_names_of_the_tokens() -> None:
    tokens = set(re.findall(r"(--[\w-]+):", (SHARED / "tokens.css").read_text()))
    assert {"--bg", "--surface", "--surface-raised", "--border", "--text", "--text-muted", "--accent", "--ok", "--warn", "--danger"} <= tokens
    for style in (SHARED / "style.css", ROOT / "unop-site/unop_site/ui/style.css"):
        text = style.read_text()
        assert set(re.findall(r"var\((--[\w-]+)", text)) <= tokens | {"--control", "--shadow"}
        assert not re.search(r"gradient\(|#[0-9a-f]{3,8}\b", text)


@pytest.mark.parametrize("file", SCRIPTS, ids=lambda file: f"{file.parts[-3]}-{file.name}")
def test_script_syntax(file: Path) -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node is not installed")
    kind = "commonjs" if file.name == "theme.js" or "unop_site" in file.parts else "module"
    result = subprocess.run([node, "--check", f"--input-type={kind}"], input=file.read_text(), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
