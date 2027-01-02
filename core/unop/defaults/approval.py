"""Terminal ApprovalDriver."""

import asyncio
import json
import sys
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import NamedTuple

from .. import system, term
from ..contracts import Action, Json

IN_FLOW = "ctx.approve"  # the connection of ctx.approve in the journal. ctx.request refuses this name


class Vote:
    """The answer of one driver that is not the terminal. The driver can pass the question to a person only if no other driver has a vote."""

    def __init__(self, alone: bool) -> None:
        self.alone, self.person = alone, False


VOTE: ContextVar[Vote | None] = ContextVar("VOTE", default=None)


class Cast(NamedTuple):
    """The answer of one gate. principal: the person, or the name of the gate if nobody can know the person."""

    granted: bool
    principal: str
    evidence: str


class Ballot:
    """The answers to one approval that the journal has. A driver of several gates uses them, and does not ask these gates again."""

    def __init__(self, votes: Mapping[str, Cast], store: Callable[[str, Cast], object]) -> None:
        self.votes, self._store = dict(votes), store
        self.lost = False  # a different person answered a gate first, thus the journal refused a vote. Read the ballot again

    def cast(self, gate: str, vote: Cast) -> None:
        self.votes[gate] = vote
        if self._store(gate, vote) is False:
            self.lost = True


BALLOT: ContextVar[Ballot | None] = ContextVar("BALLOT", default=None)


def added_driver(request: Json) -> str | None:
    """The driver that ctx.approve(driver=...) adds. Only 'unop resume' asks it, thus no other command can grant."""
    if not isinstance(request, dict) or request.get("connection") != IN_FLOW or not isinstance(args := request["args"], dict):
        return None
    return str(args["driver"]) if "driver" in args else None


def describe(action: Action) -> str:
    """Describe the live request. The text comes from the request, not from the author, except the reason of ctx.approve. json.dumps escapes controls."""
    request = action.request
    if request.connection == IN_FLOW:
        return "\n".join([f"  step    {action.step_id}", "  action  a question of the workflow. The answer sends nothing and permits no later action",
                          f"  reason  {json.dumps(request.args['reason'])} (text of the workflow author)", f"  driver  {json.dumps(request.args.get('driver'))}"])
    undo = f"undo handler {action.undo}" if action.undo else "IRREVERSIBLE"
    return "\n".join([f"  step    {action.step_id}", f"  action  {json.dumps(f'{request.op} {request.target}')}",
                      f"  args    {json.dumps(request.args)}", f"  secret  {request.secret_ref or 'none'}", f"  undo    {undo}"])


def confirm(question: str) -> bool | None:
    """Ask on the terminal. Return None without a terminal or at end of input."""
    if not sys.stdin.isatty():
        return None
    print(term.fold(question, sys.stderr), end=" [y/N] ", file=sys.stderr, flush=True)
    answer = sys.stdin.readline()
    return answer.strip().lower() in ("y", "yes") if answer else None


class CliApprovalDriver:
    def principal(self, digest: str) -> str | None:
        return system.user()

    async def ask(self, action: Action) -> bool | None:
        """Return None without a terminal. The run then suspends with exit code 75."""
        if vote := VOTE.get():
            if not vote.alone:  # else one person gives two votes, and the journal names a driver that did not answer
                return None
            vote.person = True
        return await asyncio.to_thread(confirm, f"\nApproval needed:\n{describe(action)}\nApprove?")
