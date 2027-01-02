"""Decide approvals with Cedar policies. permit approves, forbid denies, and without a policy a person decides."""

import json
import sys
from pathlib import Path
from typing import Any

import cedarpy
from unop.contracts import Action, Json
from unop.defaults.approval import CliApprovalDriver


class CedarDriver:
    """policies: a .cedar file. entities: an optional JSON file with Cedar entities. unop reads the files for each question."""

    def __init__(self, *, policies: str = "", entities: str = "") -> None:
        if not policies:
            raise ValueError("set policies = \"/path/unop.cedar\"")
        self._policies, self._entities = Path(policies).expanduser(), Path(entities).expanduser() if entities else None
        cedarpy.format_policies(self._policies.read_text(encoding="utf-8"))  # a wrong file stops the run at the start

    async def ask(self, action: Action) -> bool | None:
        try:
            answer = self._decide(action)
        except (OSError, ValueError, TypeError) as error:
            print(f"Cedar gave no answer: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            return await CliApprovalDriver().ask(action)
        print(f"Cedar: {({True: 'permit', False: 'forbid', None: 'no policy matches'})[answer]}", file=sys.stderr, flush=True)
        return await CliApprovalDriver().ask(action) if answer is None else answer

    def _decide(self, action: Action) -> bool | None:
        entities = json.loads(self._entities.read_text(encoding="utf-8")) if self._entities else []
        result: Any = cedarpy.is_authorized(request_of(action), self._policies.read_text(encoding="utf-8"), entities)
        if result.diagnostics.errors:  # a policy that failed could be a forbid
            raise ValueError("; ".join(map(str, result.diagnostics.errors))[:300])
        if result.allowed:
            return True
        return False if result.diagnostics.reasons else None


def request_of(action: Action) -> dict[str, Any]:
    request = action.request
    return {"principal": f"Step::{json.dumps(action.step_id)}", "action": f"Action::{json.dumps(request.op)}",
            "resource": f"Connection::{json.dumps(request.connection)}",
            "context": {"target": request.target, "run_id": action.run_id, "undo": action.undo is not None, "secret": request.secret_ref is not None,
                        "args": {key: _value(value) for key, value in request.args.items()}}}


def _value(value: Json) -> Json:
    """Cedar has no null and no float. Those, lists, and objects are JSON text."""
    return value if isinstance(value, (str, bool, int)) else json.dumps(value, sort_keys=True)
