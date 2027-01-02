"""Open the journal: SQLite in .runtime, or the storage plugin that the operator names."""

import sqlite3
from pathlib import Path
from typing import Any

from . import plugins, policy
from .journal import Journal


class StorageError(sqlite3.OperationalError):
    """The storage plugin is absent, does not start, or has no answer. A caller that expects a busy or damaged SQLite journal also expects this."""


def driver() -> Any:
    """The storage plugin of the operator files, or None. A workflow cannot select it."""
    layers = policy.load_operator_layers(policy.operator_policy_paths())
    names = {str(layer.data["storage"]) for layer in layers if layer.data.get("storage")}
    if len(names) > 1:
        raise StorageError(f"the operator files name different storages: {', '.join(sorted(names))}")
    try:
        return plugins.start("storage", names.pop(), layers) if names else None
    except plugins.PluginError as error:
        raise StorageError(str(error)) from error


def exists(directory: Path) -> bool:
    return (directory / "journal.db").exists() or driver() is not None


def journal(directory: Path) -> Journal:
    """shortcut: the type is Journal, because the kernel uses its read methods too. A store that is not a subclass must have them all."""
    if (plugin := driver()) is None:
        return Journal(directory, policy.retention(policy.load_operator_layers(policy.operator_policy_paths())).compression)
    store: Journal = plugin.journal(directory)
    return store
