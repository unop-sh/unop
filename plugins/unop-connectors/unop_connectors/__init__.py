"""pack:<name>: connection packs for known products. Each one is a TOML file in presets/. There is no code of a vendor."""

import tomllib
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

PRESETS = Path(__file__).parent / "presets"


def names() -> list[str]:
    return sorted(path.stem for path in PRESETS.glob("*.toml"))


def text(name: str) -> str:
    """The file of one preset, with its comments."""
    if name not in names():
        raise LookupError(f"no preset {name}. unop-connectors list shows all")
    return (PRESETS / f"{name}.toml").read_text(encoding="utf-8")


def read(name: str) -> dict[str, Any]:
    return tomllib.loads(text(name))


def __getattr__(name: str) -> Callable[[], dict[str, Any]]:
    """The entry point pack:google-drive is unop_connectors:google_drive."""
    if (preset := name.replace("_", "-")) in names():
        return partial(read, preset)
    raise AttributeError(name)
