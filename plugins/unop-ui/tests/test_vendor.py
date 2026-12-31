"""Libraries of the operator below /ui/vendor/."""

import http.client
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from unop_ui.assets import AssetError, Assets

HERE = Path(__file__).parent


@pytest.fixture
def mine(tmp_path: Path) -> Path:
    (tmp_path / "package").mkdir()
    (tmp_path / "package/index.html").write_text('<!doctype html>\n<head lang="en">\n<title>x</title></head>')
    (tmp_path / "package/login.html").write_text("<head></head>")
    (tmp_path / "private.js").write_text("private")
    (tmp_path / "ui/vendor/lib").mkdir(parents=True)
    for name in ("a.js", "b.mjs", "c.css", "d.wasm", "e.json", "f.svg", "g.woff2", "h.html", "i.png", "j.py", ".k.js"):
        (tmp_path / "ui/vendor/lib" / name).write_text(name)
    return tmp_path


def assets(mine: Path, **values: list[str]) -> Assets:
    return Assets(mine / "package", ui_dir="ui", base=mine, **values)


def test_only_the_listed_types(mine: Path) -> None:
    found = assets(mine)
    types = {name: found.read(f"ui/vendor/lib/{name}").type for name in ("a.js", "b.mjs", "c.css", "d.wasm", "e.json", "f.svg", "g.woff2")}
    assert types["a.js"] == types["b.mjs"] == "text/javascript; charset=utf-8" and types["d.wasm"] == "application/wasm"
    for name in ("h.html", "i.png", "j.py", ".k.js"):
        with pytest.raises(LookupError):
            found.read(f"ui/vendor/lib/{name}")


def test_the_package_can_have_a_vendor_directory(mine: Path) -> None:
    (mine / "package/vendor").mkdir()
    (mine / "package/vendor/own.js").write_text("package")
    assert assets(mine).read("ui/vendor/own.js").data == b"package"
    (mine / "ui/vendor/own.js").write_text("operator")
    assert assets(mine).read("ui/vendor/own.js").data == b"operator"


@pytest.mark.parametrize("name", ["../../private.js", "../theme.js", "lib/../../../private.js", "/etc/x.js", "%2e%2e/private.js", "..\\private.js", "", "lib", "lib//a.js", "a.js\n"])
def test_a_name_cannot_leave_the_directory(mine: Path, name: str) -> None:
    (mine / "ui/theme.js").write_text("x")
    with pytest.raises(LookupError):
        assets(mine).read(f"ui/vendor/{name}")


def test_a_symlink_cannot_leave_the_directory(mine: Path) -> None:
    found = assets(mine)
    (mine / "ui/mine.js").write_text("x")
    (mine / "ui/vendor/out.js").symlink_to(mine / "private.js")
    (mine / "ui/vendor/up.js").symlink_to(mine / "ui/mine.js")  # in ui_dir, but not in vendor/
    (mine / "ui/vendor/inside.js").symlink_to("lib/a.js")
    for name in ("out.js", "up.js"):
        with pytest.raises(LookupError):
            found.read(f"ui/vendor/{name}")
    assert found.read("ui/vendor/inside.js").data == b"a.js"
    shutil.rmtree(mine / "ui/vendor")
    (mine / "elsewhere").mkdir()
    (mine / "elsewhere/a.js").write_text("private")
    (mine / "ui/vendor").symlink_to(mine / "elsewhere")  # the directory itself, after the start
    with pytest.raises(LookupError):
        found.read("ui/vendor/a.js")
    with pytest.raises(AssetError, match="leaves"):
        assets(mine)


def test_the_main_page_loads_the_listed_files(mine: Path) -> None:
    found = assets(mine, vendor_scripts=["lib/a.js", "lib/b.mjs"], vendor_styles=["lib/c.css"])
    assert found.read("index.html").data.decode() == (
        '<!doctype html>\n<head lang="en">\n<link rel="stylesheet" href="/ui/vendor/lib/c.css">\n<script defer src="/ui/vendor/lib/a.js"></script>\n'
        '<script type="module" src="/ui/vendor/lib/b.mjs"></script>\n<title>x</title></head>')
    assert found.read("login.html").data == b"<head></head>"  # no library on the page that gets the token
    assert b"vendor" not in assets(mine).read("index.html").data


@pytest.mark.parametrize("values", [{"vendor_scripts": ["absent.js"]}, {"vendor_scripts": ["lib/c.css"]}, {"vendor_styles": ["lib/a.js"]}, {"vendor_scripts": ["../mine.js"]},
                                    {"vendor_scripts": ["https://cdn.example/a.js"]}, {"vendor_scripts": ['lib/a.js"><script>.js']}])
def test_a_wrong_list_stops_the_start(mine: Path, values: dict[str, list[str]]) -> None:
    with pytest.raises(AssetError, match="vendor/"):
        assets(mine, **values)


@pytest.mark.parametrize("program", ["unop_daemon.server", "unop_studio"])
def test_libraries_in_a_browser(tmp_path: Path, program: str) -> None:
    """The real server, a classic script, a module, a style, and a panel that imports a library. The page has no CSP violation."""
    pytest.importorskip(program)
    home, vendor = tmp_path / "home/.config/unop", tmp_path / "home/.config/unop/ui/vendor"
    (vendor / "three").mkdir(parents=True)
    (home / "panels/show").mkdir(parents=True)
    (tmp_path / "work").mkdir()
    (vendor / "motion.js").write_text('window.motion = { move(node) { node.style.transform = "translateX(5px)"; } };')
    (vendor / "more.mjs").write_text('import { size } from "./three/three.module.js"; window.more = size;')
    (vendor / "three/three.module.js").write_text("export const size = 3;")
    (vendor / "utilities.css").write_text(".mt-7 { margin-top: 28px; }")
    (home / "panels/show/panel.js").write_text('import { size } from "/ui/vendor/three/three.module.js";\nexport default (root, { el }) => {\n'
                                               '  const box = el("p", { class: "mt-7", id: "box" }, `size ${size}`); root.append(box); window.motion.move(box); };')
    (home / "daemon.toml").write_text('ui_dir = "ui"\n[ui]\nvendor_scripts = ["motion.js", "more.mjs"]\nvendor_styles = ["utilities.css"]\n'
                                      '[ui.panels.show]\ntitle = "Show"\ndir = "panels/show"\n')
    env = dict(os.environ) | {"HOME": str(tmp_path / "home"), "PYTHONPATH": ":".join(path for path in sys.path if path)}
    command = "from unop_studio import main; raise SystemExit(main())" if program == "unop_studio" else "from unop_daemon.server import main; raise SystemExit(main())"
    server = subprocess.Popen([sys.executable, "-c", command, "--root", str(tmp_path / "work"), "--port", "0"], env=env, stderr=subprocess.PIPE, text=True)
    try:
        assert server.stderr
        found = re.search(r":(\d+)/login", server.stderr.readline())
        assert found
        connection = http.client.HTTPConnection("127.0.0.1", int(found[1]), timeout=10)
        for path, status in (("/ui/vendor/motion.js", 200), ("/ui/vendor/../../daemon.token", 404), ("/ui/vendor/%2e%2e/theme.css", 404)):
            connection.request("GET", path)
            answer = connection.getresponse()
            answer.read()
            assert answer.status == status, path
            assert (answer.getheader("Content-Security-Policy") or "").startswith("default-src 'self';")
        if not (node := shutil.which("node")):
            pytest.skip("Node is not installed")
        done = subprocess.run([node, HERE / "vendor.mjs"], capture_output=True, text=True, timeout=90, env=env | {
            "HOME": os.environ["HOME"], "UNOP_URL": f"http://127.0.0.1:{found[1]}", "UNOP_TOKEN": (home / "daemon.token").read_text().strip()})
        if done.returncode == 77:
            pytest.skip(done.stderr)
        assert done.returncode == 0, done.stderr
    finally:
        server.terminate()
        server.wait(10)
        if server.stderr:
            server.stderr.close()
