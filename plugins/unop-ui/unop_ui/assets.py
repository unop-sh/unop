"""Find each file of a page: first in the directory of the operator, then in the package, then in this library."""

import gzip
import os
import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict
from unop.plugins import PluginError, load

SHARED = Path(__file__).parent / "ui"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
         ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp",
         ".ico": "image/x-icon", ".woff2": "font/woff2", ".wasm": "application/wasm"}
VENDOR_TYPES = {".js", ".mjs", ".css", ".wasm", ".json", ".svg", ".woff2"}
NAME = re.compile(r"[A-Za-z0-9_-][\w.-]*(?:/[A-Za-z0-9_-][\w.-]*)*", re.A)  # no "..", no hidden file, no "%"
PANEL = re.compile(r"[a-z0-9][a-z0-9-]*", re.A)
PLUGINS = "ui/plugins/"
VENDOR = "ui/vendor/"  # libraries of the operator, from the directory vendor/ of ui_dir

type Action = Literal["run", "approve", "steer", "pause", "resume", "settle", "replay", "fork", "rollback", "kill", "kill-all", "rearm", "dry-run", "edit", "create"]


class AssetError(Exception):
    """A directory of the operator is absent or not safe."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Panel(Strict):
    title: str = ""
    dir: str = ""  # empty: an installed package provides ui:<name>
    actions: list[Action] = []


class Ui(Strict):
    panels: dict[str, Panel] = {}
    vendor_scripts: list[str] = []  # files below vendor/ that the main page loads first. A .mjs file is a module
    vendor_styles: list[str] = []


@lru_cache(64)
def _gzip(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


class File(NamedTuple):
    data: bytes
    type: str

    def coded(self, accept: str | None) -> tuple[bytes, dict[str, str]]:
        """The bytes to send, and their headers. Only for files: a compressed answer with a secret and a text of a client can show the secret."""
        if not self.type.startswith(("text/", "image/svg", "application/json")):
            return self.data, {}
        wanted = any(re.fullmatch(r"gzip(;q=(1(\.0*)?|0?\.\d*[1-9]\d*))?", part.replace(" ", ""), re.I) for part in (accept or "").split(","))
        return (_gzip(self.data), {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}) if wanted else (self.data, {"Vary": "Accept-Encoding"})


def contained(root: Path, name: str) -> Path | None:
    """Return the file below root. A name or a symbolic link cannot leave it."""
    if not NAME.fullmatch(name) or Path(name).suffix not in TYPES:
        return None
    path = (root / name).resolve()
    return path if path.is_relative_to(root.resolve()) and path.is_file() else None


def vendored(root: Path, name: str) -> Path | None:
    """Return the file below the directory vendor/ of a root."""
    folder = (root / "vendor").resolve()
    return contained(folder, name) if folder.is_relative_to(root.resolve()) and Path(name).suffix in VENDOR_TYPES else None


def _directory(text: str, base: Path, key: str) -> Path:
    path = (base / Path(text).expanduser()).resolve()
    if not path.is_dir():
        raise AssetError(f"{key}: {path} is not a directory")
    for folder, names, files in os.walk(path):
        for name in (*names, *files):
            if not Path(folder, name).resolve().is_relative_to(path):
                raise AssetError(f"{key}: the symbolic link {Path(folder, name)} leaves {path}")
    return path


class Assets:
    def __init__(self, package: Path, *, ui_dir: str = "", panels: Mapping[str, Panel] | None = None, base: Path = Path(),
                 vendor_scripts: Sequence[str] = (), vendor_styles: Sequence[str] = ()) -> None:
        self._api: dict[str, Any] = {}  # an installed panel can bring addresses below /api/panels/<name>/
        self._roots = [*([_directory(ui_dir, base, "ui_dir")] if ui_dir else []), package, SHARED]
        self._head = self._tags("vendor_styles", vendor_styles, {".css": '<link rel="stylesheet" href="/{}">'}) + self._tags(
            "vendor_scripts", vendor_scripts, {".js": '<script defer src="/{}"></script>', ".mjs": '<script type="module" src="/{}"></script>'})
        self.panels = dict(panels or {})
        self._panels = {name: self._panel(name, panel, base) for name, panel in self.panels.items()}

    def _tags(self, key: str, names: Sequence[str], tags: Mapping[str, str]) -> str:
        for name in names:
            if Path(name).suffix not in tags or not any(vendored(root, name) for root in self._roots):
                raise AssetError(f"ui.{key}: ui_dir has no file vendor/{name} of the type {' or '.join(tags)}")
        return "".join(tags[Path(name).suffix].format(VENDOR + name) + "\n" for name in names)  # NAME permits no quote and no space

    def _panel(self, name: str, panel: Panel, base: Path) -> Path:
        key = f"ui.panels.{name}"
        if not PANEL.fullmatch(name):
            raise AssetError(f"{key}: use lowercase letters, digits, and -")
        try:
            provider = None if panel.dir else load(f"ui:{name}")
            path = _directory(str(provider()) if provider else panel.dir, base, key)
            self._api[name] = getattr(provider, "api", None)
        except PluginError as error:
            raise AssetError(f"{key}: {error}. Install it, or set dir") from error
        if contained(path, "panel.js") is None:
            raise AssetError(f"{key}: {path} has no panel.js")
        return path

    def read(self, name: str) -> File:
        """A file of the page. Each client that reaches the port can read it, also before the sign-in."""
        for root in self._roots:
            if path := vendored(root, name.removeprefix(VENDOR)) if name.startswith(VENDOR) else contained(root, name):
                data = path.read_bytes()
                if name == "index.html" and self._head:  # not login.html: no library is near the token
                    data = re.sub(rb"<head[^>]*>\n?", lambda found: found[0] + self._head.encode(), data, count=1)
                return File(data, TYPES[path.suffix])
        raise LookupError("no such address. Open / for the page")

    def all(self, name: str) -> list[str]:
        """The shared file, then the file of the package. The file of the operator replaces both."""
        found = [path.read_text(encoding="utf-8") for root in self._roots if (path := contained(root, name))]
        return found[:1] if len(self._roots) > 2 and contained(self._roots[0], name) else found[::-1]

    def read_panel(self, name: str) -> File:
        """name is <panel>/<file>. The caller checked the identity of the client."""
        panel, _, file = name.partition("/")
        if panel in self._panels:
            for root, part in (*((root, PLUGINS + name) for root in self._roots[:-2]), (self._panels[panel], file)):  # the operator can replace one file
                if path := contained(root, part):
                    return File(path.read_bytes(), TYPES[path.suffix])
        raise LookupError("no such address")

    def call(self, method: str, name: str, workspace: Any, query: Mapping[str, str], body: Mapping[str, Any]) -> Any:
        """name is <panel>/<call>. A change needs its name in the actions of the panel. The caller checked the identity of the client."""
        panel, _, action = name.partition("/")
        if not (api := self._api.get(panel)):
            raise LookupError(f"no panel {panel} has addresses here")
        if method != "GET" and action not in self.panels[panel].actions:
            raise PermissionError(f"the panel {panel} has no action {action}")
        return api(workspace, method, action, query, body)

    def describe(self) -> list[dict[str, object]]:
        return [{"name": name, "title": panel.title or name, "actions": panel.actions} for name, panel in self.panels.items()]
