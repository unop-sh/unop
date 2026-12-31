"""ui:studio: a graph of a workflow, made from its files. unop-daemon shows it as a tab, and unop-studio is a daemon that opens it first."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from unop_daemon import files, server
from unop_daemon.hooks import Refuse
from unop_daemon.workspace import Rejected, Workspace
from unop_ui.assets import Panel

from . import edit, graph


def panel() -> Path:
    return Path(__file__).parent / "ui"


def _api(workspace: Workspace, method: str, name: str, query: Mapping[str, str], body: Mapping[str, Any]) -> Any:
    match method, name:
        case "GET", "graph":
            return graph.build(workspace, query.get("path"))
        case "POST", "edit":
            versions, change = body.get("versions"), body.get("change")
            if not isinstance(versions, dict) or not isinstance(change, dict):
                raise Refuse(400, "versions and change must be JSON objects")
            try:
                with files.EDIT:
                    diff = edit.apply(workspace, body.get("path"), versions, change)
            except edit.Conflict as error:
                raise Rejected(str(error)) from None
            except (OSError, RecursionError, ValueError) as error:
                raise Refuse(400, str(error)) from None
            return {"diff": diff, "graph": graph.build(workspace, body.get("path"))}
    raise LookupError("no such address")


panel.api = _api  # type: ignore[attr-defined]  # unop_ui.assets reads it


def main(argv: Sequence[str] | None = None) -> int:
    return server.main(argv, prog="unop-studio", port=7071, panels={"studio": Panel(title="Studio", actions=["dry-run", "edit", "create", "approve"])})
