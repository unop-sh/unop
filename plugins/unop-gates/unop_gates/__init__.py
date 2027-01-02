"""Combine approval plugins: all, any, quorum, escalate, and a verifier workflow. Each unclear result is None, never True.

An exception of a driver is not caught, as in the engine: the step fails, and the action does not start.
"""

import asyncio
import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, NamedTuple, Protocol, Self

from pydantic import Field, ValidationError, model_validator

from unop import hooks, plugins, policy
from unop.contracts import Action, ApprovalDriver
from unop.defaults.approval import BALLOT, VOTE, Ballot, Cast, CliApprovalDriver, Vote
from unop.schema import Strict

IN_GATE = "UNOP_IN_GATE"  # set in a verifier workflow. Any value from outside can only stop verifiers
MAX_RECEIPT = 300
MAX_DETAIL = 100  # of one driver in the receipt
MAX_EVIDENCE = 100  # receipts in memory
# shortcut: a fixed list, until a driver can say that it stops when its task is cancelled.
# These modules read the terminal in a thread. Python cannot stop it, thus it would take the next input line of the fallback.
READS_TERMINAL = ("unop.defaults.approval", "unop_codeword", "unop_opa", "unop_cedar")

type Item = Annotated[str, Field(min_length=1)] | Gate
type Seconds = Annotated[int, Field(gt=0, le=24 * 3600)]


class ApprovalVerdict(Strict):
    """The output of a verifier workflow."""

    approved: bool
    reason: str = Field(max_length=500)


class Quorum(Strict):
    required: int = Field(ge=1)
    drivers: list[Item] = Field(min_length=1)
    distinct_principals: bool = True


class Escalate(Strict):
    primary: Item
    timeout_s: Seconds
    fallback: Item


class Verifier(Strict):
    path: str
    timeout_s: Seconds = 60


class Gate(Strict):
    """One gate: exactly one of the five keys."""

    all: list[Item] | None = Field(None, min_length=1)
    any: list[Item] | None = Field(None, min_length=1)
    quorum: Quorum | None = None
    escalate: Escalate | None = None
    workflow: Verifier | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if sum(value is not None for value in (self.all, self.any, self.quorum, self.escalate, self.workflow)) != 1:
            raise ValueError("set exactly one of all, any, quorum, escalate, workflow")
        return self


class Settings(Gate):
    gates: dict[str, Gate] = {}
    max_gate_depth: int = Field(4, ge=1, le=16)
    trust_as: bool = False  # the name of 'unop approve --as' is a person that a server signed in


def _names(who: str) -> set[str]:
    """alice (uid:501) is alice in the server that signed in this person, and uid:501 in the system."""
    name, _, user = who.partition(" (")
    return {name, user.removesuffix(")")} - {""}


def _same(who: str, seen: Mapping[str, str]) -> str | None:
    """The principal in seen that is the same person. Two names that one server signed in under one system user are two persons."""
    return next((other for other in seen if who == other or {who} & _names(other) or {other} & _names(who)), None)


class Answer(NamedTuple):
    granted: bool | None
    evidence: str = ""  # names the drivers that decided
    who: frozenset[str] = frozenset()  # the principals that decided


OPEN = Answer(None)


@dataclass
class Poll:
    """How to look for answers. The ballot has the stored ones."""

    ballot: Ballot
    say: Callable[[str], None]
    ask: bool = True  # False: use only stored answers
    target: str | None = None  # ask only this driver
    given: Cast | None = None  # the answer of the target, if a person gave it already

    def draft(self, **change: Any) -> "Poll":
        """A copy that stores nothing. See keep()."""
        return replace(self, ballot=Ballot(self.ballot.votes, lambda gate, vote: None), **change)

    def news(self, draft: "Poll") -> dict[str, Cast]:
        return {gate: vote for gate, vote in draft.ballot.votes.items() if gate not in self.ballot.votes}

    def keep(self, draft: "Poll") -> None:
        for gate, vote in self.news(draft).items():
            self.ballot.cast(gate, vote)


def explain(gate: Gate, named: Mapping[str, Gate]) -> str:
    """The rule in words."""
    def item(value: Item) -> str:
        if isinstance(value, str):
            return explain(named[value[5:]], named) if value.startswith("gate:") and value[5:] in named else value
        return explain(value, named)

    if gate.quorum:
        people = " from different persons or systems" if gate.quorum.distinct_principals else ""
        return f"{gate.quorum.required} approvals{people} are necessary, from these {len(gate.quorum.drivers)}: {'; '.join(map(item, gate.quorum.drivers))}"
    if gate.escalate:
        return f"first {item(gate.escalate.primary)}; without an answer in {gate.escalate.timeout_s} seconds, {item(gate.escalate.fallback)}"
    if gate.workflow:
        return f"the workflow {Path(gate.workflow.path).name} decides"
    return f"each of these must approve: {'; '.join(map(item, gate.all))}" if gate.all else f"one of these must approve: {'; '.join(map(item, gate.any or []))}"


class Node(Protocol):
    leaves: dict[str, Any]  # each driver below this node

    async def decide(self, action: Action, poll: Poll) -> Answer: ...


async def _ask(node: Node, action: Action, poll: Poll) -> Answer:
    """An expired action is refused, also if the answer came too late."""
    if time.time() < action.expires_at:
        answer = await node.decide(action, poll)
        if time.time() < action.expires_at:
            return answer
    return Answer(False, "the action is expired")


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _detail(text: str) -> str:
    text = "".join(char if char.isprintable() else " " for char in text)
    return text if len(text) <= MAX_DETAIL else text[:MAX_DETAIL - 3] + "..."


class _Leaf:
    """One driver, or one verifier workflow. Its stored answer counts, and then it is not asked again.

    A no of a system is not stored: it can say yes later, for example after the approval of a ticket. A no of a person stays.
    """

    def __init__(self, gate: str, driver: Any) -> None:
        self.gate, self.leaves = gate, {gate: driver}

    def known(self, poll: Poll) -> str | None:
        """The person that would answer, if that is known before the question."""
        return poll.given.principal if poll.given and poll.target == self.gate else None

    async def decide(self, action: Action, poll: Poll) -> Answer:
        if (vote := poll.ballot.votes.get(self.gate)) is None:
            if not poll.ask or poll.target not in (None, self.gate):
                return OPEN
            if (vote := poll.given or await self.question(action)) is None:
                return OPEN
            if vote.granted or isinstance(self, _Driver) and hasattr(self.driver, "principal"):
                poll.ballot.cast(self.gate, vote)
        return Answer(vote.granted, vote.evidence, frozenset({vote.principal}))

    async def question(self, action: Action) -> Cast | None:
        raise NotImplementedError


class _Driver(_Leaf):
    """gate is the name of the driver, or NAME#2 for its second place in a quorum."""

    def __init__(self, gate: str, driver: ApprovalDriver) -> None:
        super().__init__(gate, driver)
        self.driver = driver

    def known(self, poll: Poll) -> str | None:
        return super().known(poll) or (self.driver.principal("") if hasattr(self.driver, "principal") else None)

    async def question(self, action: Action) -> Cast | None:
        token = VOTE.set(None if self.gate.startswith("terminal") and type(self.driver) is CliApprovalDriver else Vote(alone=False))
        try:
            answer = await self.driver.ask(action)
        finally:
            VOTE.reset(token)
        if answer is None:
            return None
        who, detail = _detail(self.driver.principal(action.digest) or "") if hasattr(self.driver, "principal") else "", ""
        try:  # as in the engine: a receipt never changes the decision
            if receipt := getattr(self.driver, "receipt", None):
                detail = _detail(receipt(action.digest) or "")
        except Exception as error:
            _say(f"approval: {self.gate} gave no receipt: {type(error).__name__}")
        detail = detail or who
        return Cast(answer is True, who or self.gate, f"{self.gate} ({detail})" if detail else self.gate)


class _Count:
    """M of N in the written order. all is N of N, and any is 1 of N.

    distinct: the principals of two answers that count are never the same. An answer that breaks this rule is not stored, thus its place stays free.
    """

    def __init__(self, label: str, required: int, nodes: list[Node], distinct: bool = False) -> None:
        self.label, self.required, self.nodes, self.distinct = label, required, nodes, distinct
        self.leaves = {name: leaf for node in nodes for name, leaf in node.leaves.items()}

    async def decide(self, action: Action, poll: Poll) -> Answer:
        found: dict[int, Answer] = {}
        seen: dict[str, str] = {}  # principal: its evidence

        def result() -> Answer | None:
            for granted, enough in ((True, self.required), (False, len(self.nodes) - self.required + 1)):
                same = [found[place] for place in sorted(found) if found[place].granted is granted]
                if len(same) >= enough:
                    text = f"[{self.label}{'' if granted else ' denied'}: {', '.join(answer.evidence for answer in same)}]"
                    return Answer(granted, text, frozenset().union(*(answer.who for answer in same)))
            return None

        def progress() -> None:
            granted = [found[place] for place in sorted(found) if found[place].granted]
            names = ", ".join(sorted(frozenset().union(*(answer.who for answer in granted))))
            unit = f"distinct principals approved{': ' if names else ''}{names}" if self.distinct else "approvals"
            poll.say(f"approval: {self.label}: {len(granted)} of {self.required} {unit}")

        for place, node in enumerate(self.nodes):  # the stored answers first: a new answer must not repeat one of their principals
            answer = await _ask(node, action, poll.draft(ask=False, say=(lambda text: None) if poll.ask else poll.say))
            stored = {vote.principal: vote.evidence for gate in node.leaves if (vote := poll.ballot.votes.get(gate))}
            if answer.granted is not None and not (self.distinct and any(_same(who, seen) for who in answer.who)):
                found[place] = answer
            seen = stored | seen
        if done := result():
            return done
        if self.required > 1 and (found or not poll.ask):
            progress()
        waiting = [place for place in range(len(self.nodes)) if place not in found] if poll.ask else []
        for left, place in zip(reversed(range(len(waiting))), waiting):
            node, draft = self.nodes[place], poll.draft()
            who = node.known(poll) if isinstance(node, _Leaf) and node.gate not in poll.ballot.votes and poll.target in (None, node.gate) else None
            if self.distinct and who and (twice := _same(who, seen)):
                poll.say(f"approval: {self.label}: {' + '.join(node.leaves)} waits for a different person. {twice} already answered: {seen[twice]}")
            else:
                answer = await _ask(node, action, draft)
                new = {vote.principal: vote.evidence for vote in poll.news(draft).values()}
                if self.distinct and (twice := next(filter(None, (_same(who, seen) for who in sorted(answer.who | new.keys()))), None)):
                    poll.say(f"approval: {self.label}: the answer of {' + '.join(node.leaves)} does not count. {twice} already answered: {seen[twice]}")
                else:
                    poll.keep(draft)
                    seen = new | seen
                    if answer.granted is not None:
                        found[place] = answer
                        if done := result():
                            return done
                        if self.required > 1:
                            progress()
            if poll.target is None and sum(bool(answer.granted) for answer in found.values()) + left < self.required:  # do not ask a person in vain
                break
        return OPEN


class _Escalate:
    def __init__(self, primary: Node, timeout_s: int, fallback: Node) -> None:
        self.primary, self.timeout_s, self.fallback = primary, timeout_s, fallback
        self.leaves = primary.leaves | fallback.leaves
        for name, leaf in primary.leaves.items():
            if any(base.__module__.startswith(READS_TERMINAL) for base in type(leaf).__mro__):
                raise ValueError(f"escalate: {name} reads the terminal and cannot stop after timeout_s. Use it as the fallback, or use any = [...]")

    async def decide(self, action: Action, poll: Poll) -> Answer:
        answer, draft = OPEN, poll.draft()
        limit = asyncio.timeout(self.timeout_s)
        try:
            async with limit:
                answer = await _ask(self.primary, action, draft)
        except TimeoutError:
            if not limit.expired():  # an error of the driver itself
                raise
        end = limit.when()
        if limit.expired() or end is not None and asyncio.get_running_loop().time() >= end:  # a late answer does not count, and is not stored
            answer = OPEN
            _say(f"approval: {' + '.join(self.primary.leaves)} gave no answer in {self.timeout_s} s")
        else:
            poll.keep(draft)
        if answer.granted is None:
            if poll.target:  # the primary was not asked, thus the time of the fallback did not come
                return OPEN
            answer = await _ask(self.fallback, action, poll)
            answer = answer._replace(evidence=f"fallback {answer.evidence}")
        return answer._replace(evidence=f"[escalate{'' if answer.granted else ' denied'}: {answer.evidence}]")


class _Verifier(_Leaf):
    def __init__(self, path: str, timeout_s: int) -> None:
        file = Path(path).expanduser()
        if not file.is_absolute() or not file.is_file():
            raise ValueError(f"workflow: {path} must be the absolute path of a file")
        self.path, self.timeout_s = file.resolve(), timeout_s
        super().__init__(f"workflow {self.path}", self)

    async def question(self, action: Action) -> Cast | None:
        if os.environ.get(IN_GATE):
            return _no_answer(self.path, "a verifier workflow cannot start a verifier workflow")
        try:  # in the folder of the verifier: Python imports from the current folder, and that can belong to an author
            code, out, err = await hooks._execute(
                [*hooks.CLI, "run", str(self.path), "--json", "--vars", "-"],
                {"action": action._asdict() | {"request": action.request._asdict()}}, self.path.parent, self.timeout_s, {IN_GATE: "1"})
        except TimeoutError:
            return _no_answer(self.path, f"no result in {self.timeout_s} s")
        except OSError as error:
            return _no_answer(self.path, f"it did not start: {type(error).__name__}")
        if code == 77:
            return _no_answer(self.path, f"it is not accepted. In a terminal: {policy.program()} check {shlex.quote(str(self.path))} --accept")
        if code != 0:
            return _no_answer(self.path, "it waits for an approval" if code == 75 else f"exit code {code}: {json.dumps(err.strip()[-300:])}")
        try:
            result = json.loads(out)
            verdict = ApprovalVerdict.model_validate(result["output"])
            run_id = str(result["run_id"])
        except (KeyError, TypeError, ValueError):  # ValidationError is a ValueError
            return _no_answer(self.path, "the output is not ApprovalVerdict(approved: bool, reason: str)")
        reason = json.dumps(verdict.reason)  # escapes controls and quotes: the text can come from a model
        _say(f"approval: workflow {self.path.name}: {'approved' if verdict.approved else 'denied'}: {reason}")
        return Cast(verdict.approved, self.gate, f"workflow {self.path.name} ({_detail(f'{run_id} {reason}')})")


def _no_answer(path: Path, problem: str) -> Cast | None:
    _say(f"approval: no answer from workflow {path}: {problem}")
    return None


class ComposeDriver:
    """The settings are [plugins.compose] of the operator policy: one gate, and optional named gates."""

    def __init__(self, **table: Any) -> None:
        try:
            self._settings = Settings.model_validate(table)
        except ValidationError as error:  # a list item is a text or a gate: the deepest error is the useful one
            worst = max(error.errors(), key=lambda item: (len(item["loc"]), item["type"] != "string_type"))
            raise ValueError(f"{'.'.join(map(str, worst['loc'])) or 'compose'}: {worst['msg']}") from None
        self.trust_as = self._settings.trust_as
        installed = plugins.discover()
        for name in ("terminal", *self._settings.gates):
            if f"approval:{name}" in installed or name in self._settings.gates and name in ("terminal", "compose"):
                raise ValueError(f"{name} is the name of a gate or of the terminal, and also of an approval driver. Use a different name")
        self._drivers: dict[str, _Driver] = {}
        self._started: dict[str, ApprovalDriver] = {}
        self._used: set[str] = set()
        self._evidence: dict[str, str] = {}
        self._root = self._gate(self._settings, ())
        if unused := self._settings.gates.keys() - self._used:
            raise ValueError(f"no gate uses gates.{min(unused)}. Refer to it as \"gate:{min(unused)}\"")

    async def ask(self, action: Action) -> bool | None:
        return await self._decide(action, Poll(self._ballot(), _say))

    async def vote(self, action: Action, granted: bool, *, gate: str | None, principal: str) -> bool | None:
        """Record the answer of one gate, and ask no other gate. terminal: the caller has the answer of the person. Another gate asks for its own proof."""
        ballot = self._ballot()
        name = gate or "terminal"
        open_gates = [leaf for leaf in self._root.leaves if leaf not in ballot.votes]
        target = next((leaf for leaf in open_gates if leaf == name or leaf.startswith(f"{name}#")), None)
        if target is None:
            raise LookupError(f"{name} is not an open gate of this approval. Open gates: {', '.join(open_gates) or 'none'}. Choose one with --gate")
        by_hand = target.partition("#")[0] == "terminal"
        if not granted and not by_hand:
            raise ValueError(f"only {name} itself can deny. To deny the action, use --deny without --gate")
        said: list[str] = []
        poll = Poll(ballot, said.append, target=target, given=Cast(granted, principal, f"{target} ({principal})") if by_hand else None)
        answer = await self._decide(action, poll)
        if target not in ballot.votes:
            raise ValueError(said[-1].removeprefix("approval: ") if said and "already answered" in said[-1] else
                             f"{target} gave no approval, or it is the fallback of a different gate. Use 'unop resume <run_id>'")
        for line in said:
            _say(line)
        return answer

    def explain(self) -> str:
        text = explain(self._settings, self._settings.gates)
        return f"{text}. trust_as is on: who can start unop as this system user can answer in each name" if self.trust_as else text

    async def status(self, action: Action) -> dict[str, Any]:
        """The rule, the stored answers, and the open gates, for a page that shows the approval. It asks nobody."""
        ballot, said = self._ballot(), list[str]()
        answer = await _ask(self._root, action, Poll(ballot, said.append, ask=False))
        return {"rule": self.explain(), "distinct": bool(self._settings.quorum and self._settings.quorum.distinct_principals), "progress": [line.removeprefix("approval: ") for line in said], "result": answer.granted,
                "votes": [{"gate": gate, **vote._asdict()} for gate, vote in ballot.votes.items()],
                "open": [leaf for leaf in self._root.leaves if leaf not in ballot.votes]}

    @staticmethod
    def _ballot() -> Ballot:
        return BALLOT.get() or Ballot({}, lambda gate, vote: None)

    async def _decide(self, action: Action, poll: Poll) -> bool | None:
        self._evidence.pop(action.digest, None)
        answer, evidence, _ = await _ask(self._root, action, poll)
        if answer is not None:
            if len(self._evidence) >= MAX_EVIDENCE:
                del self._evidence[next(iter(self._evidence))]
            text = evidence[1:-1] if evidence.startswith("[") else evidence
            self._evidence[action.digest] = text if len(text) <= MAX_RECEIPT else text[:MAX_RECEIPT - 3] + "..."
        return answer

    def receipt(self, digest: str) -> str | None:
        """The drivers that decided this action, with their own receipts."""
        return self._evidence.get(digest)

    def _gate(self, gate: Gate, above: tuple[str, ...]) -> Node:
        """above: one name for each gate that contains this one. An inline gate has the name ''."""
        if len(above) >= self._settings.max_gate_depth:
            raise ValueError(f"more than {self._settings.max_gate_depth} gates are in each other. See max_gate_depth")

        def nodes(items: list[Item]) -> list[Node]:
            if double := [item for item in items if isinstance(item, str) and items.count(item) > 1]:
                raise ValueError(f"{double[0]} is two times in one gate")
            return [self._node(item, above) for item in items]

        if gate.workflow:
            return _Verifier(gate.workflow.path, gate.workflow.timeout_s)
        if gate.escalate:
            return _Escalate(self._node(gate.escalate.primary, above), gate.escalate.timeout_s, self._node(gate.escalate.fallback, above))
        if gate.quorum:
            required, distinct = gate.quorum.required, gate.quorum.distinct_principals
            children: list[Node] = []
            for number, item in enumerate(gate.quorum.drivers):
                place = gate.quorum.drivers[:number].count(item) + 1
                if place > 1 and not (distinct and isinstance(item, str) and hasattr(self._driver(item), "principal")):
                    raise ValueError(f"{item} is two times in one quorum. Only a driver that names the person can be there again, and only with distinct_principals")
                children.append(self._node(item, above, place))
            if required > len(children):
                raise ValueError(f"quorum: required = {required}, but there are {len(children)} drivers")
            seen: set[str] = set()
            for child in children:
                if both := seen & child.leaves.keys():
                    raise ValueError(f"quorum: {min(both)} can count two times")
                seen |= child.leaves.keys()
            return _Count(f"quorum {required}/{len(children)}", required, children, distinct)
        if gate.all:
            return _Count("all", len(gate.all), nodes(gate.all))
        return _Count("any", 1, nodes(gate.any or []))

    def _node(self, item: Item, above: tuple[str, ...], place: int = 1) -> Node:
        if not isinstance(item, str):
            return self._gate(item, (*above, ""))
        kind, colon, name = item.partition(":")
        if colon and kind == "gate":
            if name not in self._settings.gates:
                raise ValueError(f"there is no table gates.{name}")
            if name in above:
                raise ValueError(f"the gates are a cycle: {' -> '.join([*filter(None, above), name])}")
            self._used.add(name)
            return self._gate(self._settings.gates[name], (*above, name))
        name = item if place == 1 else f"{item}#{place}"
        if name not in self._drivers:
            self._drivers[name] = _Driver(name, self._driver(item))
        return self._drivers[name]

    def _driver(self, name: str) -> ApprovalDriver:
        if name not in self._started:
            self._started[name] = self._start(name)
        return self._started[name]

    @staticmethod
    def _start(name: str) -> ApprovalDriver:
        if name == "terminal":
            return CliApprovalDriver()
        if name == "compose" or plugins.load(f"approval:{name}") is ComposeDriver:
            raise ValueError("compose cannot contain compose. Use a gate")
        driver: ApprovalDriver = plugins.start("approval", name, policy.load_operator_layers(policy.operator_policy_paths()))
        return driver
