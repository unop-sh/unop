"""The stored answers of the gates of one approval, and a decision from outside the run ('unop approve', or a server that signs in persons)."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

from . import plugins, policy, retention
from .contracts import Action, Json, Request
from .defaults.approval import BALLOT, Ballot, Cast, added_driver
from .journal import Journal


class DecisionError(Exception):
    """The approval cannot get this decision here."""


def open_ballot(journal: Journal, run_id: str, approval_id: str, clean: Callable[[Json], Json]) -> Ballot:
    votes = {vote["gate"]: Cast(vote["granted"], vote["principal"], vote["evidence"]) for vote in journal.votes(run_id, approval_id)}
    known = set(votes)

    def store(gate: str, vote: Cast) -> bool:
        kept = journal.vote(approval_id, gate, vote.granted, str(clean(vote.principal)), str(clean(vote.evidence)), known)
        if kept:
            known.add(gate)
        return kept

    return Ballot(votes, store)


def driver_of_gates(journal: Journal, approval_id: str) -> tuple[Any, Action, Ballot] | None:
    """The one driver of the operator that has gates (ApprovalVotes), the action, and the stored answers. None: there is no such driver."""
    layers = policy.load_operator_layers(policy.operator_policy_paths())
    row = journal.approval_action(approval_id)
    if row is None or len(names := policy.approval_drivers(layers)) != 1:
        return None
    driver = plugins.start("approval", names[0], layers)
    if not hasattr(driver, "vote"):
        return None
    action = Action(row["action_digest"], row["run_id"], row["step_id"], Request(**row["request"]), row["undo_handler"], row["expires_at"])
    return driver, action, open_ballot(journal, row["run_id"], approval_id, retention.redactor([json.dumps(row["request"])]).clean)


def status(journal: Journal, approval_id: str) -> dict[str, Any] | None:
    """The rule, the stored answers, and the open gates, for a person. It asks nobody. None: one answer decides."""
    if (found := driver_of_gates(journal, approval_id)) is None or not hasattr(found[0], "status"):
        return None
    driver, action, ballot = found
    token = BALLOT.set(ballot)
    try:
        result: dict[str, Any] = asyncio.run(driver.status(action))
    finally:
        BALLOT.reset(token)
    return result


def decide(journal: Journal, approval_id: str, granted: bool, *, principal: str, actor: str, gate: str | None = None) -> bool | None:
    """Record a decision, or the answer of one gate. Return the result, or None if more answers are necessary.

    principal: the person that this program knows. A name that the caller only claims goes into actor.
    """
    names = policy.approval_drivers(policy.load_operator_layers(policy.operator_policy_paths()))
    row = journal.approval_action(approval_id)
    absent = f"approval {approval_id} does not exist, is expired, or has a decision. 'unop runs' lists the runs, and 'unop resume RUN_ID' shows the open approvals of a run"
    if gate is None and not granted or not names:  # each person who can use this command can stop an action
        if gate is not None:
            raise DecisionError("the operator policy has no gates. Use the command without --gate")
        if granted and row and (added := added_driver(row["request"])) is not None:
            raise DecisionError(f"the workflow added the approval driver {json.dumps(added)}, and it must decide. Use 'unop resume <run_id>' in a terminal. A denial is possible: --deny")
        if not journal.decide(approval_id, granted, actor):
            raise DecisionError(absent)
        return granted
    found = driver_of_gates(journal, approval_id)
    if row is None or row["state"] != "PENDING":
        raise DecisionError(absent)
    if found is None or added_driver(row["request"]) is not None:
        raise DecisionError(f"approval driver {'+'.join(names)} must decide. Use 'unop resume <run_id>'")
    driver, action, ballot = found
    if getattr(driver, "trust_as", False):  # the operator declared that a server signs in the persons of --as
        principal = actor
    token = BALLOT.set(ballot)
    try:
        answer: bool | None = asyncio.run(driver.vote(action, granted, gate=gate, principal=principal))
    except (LookupError, ValueError) as error:
        raise DecisionError(str(error)) from None
    finally:
        BALLOT.reset(token)
    if ballot.lost:
        return decide(journal, approval_id, granted, principal=principal, actor=actor, gate=gate)
    if answer is not None:
        evidence = getattr(driver, "receipt", lambda digest: None)(action.digest)
        journal.decide(approval_id, answer, f"{names[0]} ({evidence})" if evidence else names[0])  # False: a second person was faster with the same result
    return answer
