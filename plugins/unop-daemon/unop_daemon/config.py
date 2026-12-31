"""Operator file ~/.config/unop/daemon.toml and the API token."""

import os
import secrets
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from unop_ui.assets import Ui
from unop_ui.users import LONGEST_S


class ConfigError(Exception):
    """The operator file or the token file is not safe or not valid."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Webhook(Strict):
    path: str
    secret_ref: str


class WorkspaceTable(Strict):
    path: str  # relative to ~/.config/unop
    webhooks: dict[str, Webhook] = {}  # /hooks/<workspace>/<name>


class Config(Strict):
    host: str = "127.0.0.1"
    allowed_hosts: list[str] = []
    webhooks: dict[str, Webhook] = {}  # of the default workspace: /hooks/<name>
    workspaces: dict[str, WorkspaceTable] = {}
    ui_dir: str = ""  # files that replace the files of the page, relative to ~/.config/unop
    ui: Ui = Ui()
    users: dict[str, Any] = {}  # [users.<name>]: the package unop-access reads it
    access: dict[str, Any] = {}  # [access.oidc] and [access.proxy]: the same package reads it
    session_max_s: int = Field(default=LONGEST_S, ge=60, le=2592000)  # the maximum life of a lease of a laptop, and the life of a sign-in on the page
    metrics_token_ref: str = ""  # env://NAME or file:///path: a token that opens GET /metrics only


def directory() -> Path:
    return Path.home() / ".config/unop"


def load() -> Config:
    path = directory() / "daemon.toml"
    try:
        return Config.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return Config()
    except ValidationError as error:
        first = error.errors()[0]
        raise ConfigError(f"{path}: {'.'.join(map(str, first['loc']))}: {first['msg']}") from error
    except (OSError, ValueError) as error:
        raise ConfigError(f"{path}: {error}") from error


def token() -> str:
    """Return the API token. Create it at the first start."""
    path = directory() / "daemon.token"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.stat().st_mode & 0o077:
            raise ConfigError(f"other users can read {path}. Use chmod 600, or delete it to get a new token") from None
        value = path.read_text(encoding="utf-8").strip()
        if len(value) < 32:
            raise ConfigError(f"{path} has no valid token. Delete it to get a new token") from None
        return value
    value = secrets.token_urlsafe(32)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(value + "\n")
    return value
