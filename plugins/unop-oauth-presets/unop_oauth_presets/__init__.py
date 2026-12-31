"""oauth_presets:default: public addresses of OAuth 2.0 providers for 'unop oauth login --preset'."""

import tomllib
from collections.abc import Mapping
from pathlib import Path


def presets() -> Mapping[str, Mapping[str, str]]:
    return tomllib.loads(Path(__file__).with_name("presets.toml").read_text(encoding="utf-8"))
