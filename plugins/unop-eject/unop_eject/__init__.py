"""A runner that answers from compiled rules. It asks the model only for an input that no rule covers."""

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from unop.contracts import AgentDone, AgentRequest, AgentRunner, AgentSuspended, Invoke, Json, RunnerCapabilities, RunnerSpec, ToolCall
from unop.manifest import digest

TOKEN = re.compile(r"-?\d+(?:\.\d+)?(?![\w.-]*\w)|\w[\w.-]*\w|\w|\s+|[^\w\s]")
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
type Slots = Mapping[str, str]


class Anomaly(Exception):
    """No rule covers this input, and no model can answer."""


def tokens(text: str) -> list[str]:
    return TOKEN.findall(text)


def text_of(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def permits(limit: Mapping[str, Any], value: str) -> bool:
    """A limit is {"any": true}, {"in": [...]}, or {"range": [low, high]}."""
    if "range" in limit:
        low, high = limit["range"]
        return NUMBER.fullmatch(value) is not None and low <= float(value) <= high
    return bool(limit.get("any")) or value in limit.get("in", ())


def match(pattern: Sequence[str | int], text: str, limits: Mapping[str, Mapping[str, Any]], *, check: bool = True) -> dict[str, str] | None:
    """Compare a text with a pattern: a string is a constant, and a number is the ID of a slot."""
    found = tokens(text)
    parts = [token for part in pattern for token in (tokens(part) if isinstance(part, str) else [part])]
    if len(found) != len(parts):
        return None
    slots: dict[str, str] = {}
    for part, token in zip(parts, found):
        if isinstance(part, int):
            if check and not permits(limits.get(str(part), {}), token):
                return None
            slots[str(part)] = token
        elif part != token:
            return None
    return slots


def fill(value: Any, slots: Slots) -> Any:
    """{"$": [...]} is a text with slots. {"$n": id} is a number from a slot."""
    if isinstance(value, dict):
        if value.keys() == {"$"}:
            return "".join(slots[str(part)] if isinstance(part, int) else part for part in value["$"])
        if value.keys() == {"$n"}:
            return json.loads(slots[str(value["$n"])])
        return {key: fill(item, slots) for key, item in value.items()}
    return [fill(item, slots) for item in value] if isinstance(value, list) else value


class Compiled:
    """rules: see README.md. file: the workflow file, whose manifest names the model for the other inputs. None: no model."""

    def __init__(self, rules: Sequence[Mapping[str, Any]], file: str | None = None) -> None:
        self.rules, self.file = rules, file
        self._model: AgentRunner | None = None

    def _other(self) -> AgentRunner | None:
        if self._model is None and self.file:
            from unop import policy, runtime
            from unop.manifest import load

            manifest = load(Path(self.file))
            operator = policy.load_operator_layers(policy.operator_policy_paths())
            self._model = runtime.load_runner(manifest, [*operator, policy.accepted_layer(operator, manifest.data)])
        return self._model

    def spec(self, model: str | None) -> RunnerSpec:
        settings: dict[str, Json] = {"rules": digest("rules", json.loads(json.dumps(self.rules)))}
        if (other := self._other()) is None:
            return RunnerSpec("compiled", "1", "rules", settings, RunnerCapabilities("strict", False, "native"))
        spec = other.spec(model)
        # restart_step would repeat calls that a rule made, thus this runner keeps its own continuation
        return RunnerSpec(f"compiled+{spec.adapter}", f"1+{spec.version}", spec.model, {**spec.settings, **settings}, spec.capabilities)

    def choose(self, req: AgentRequest) -> tuple[Mapping[str, Any], dict[str, str]] | None:
        """The one rule for this input. Two rules with different answers are no rule."""
        schema = digest("schema", TypeAdapter(req.output_type).json_schema())
        found: list[tuple[Mapping[str, Any], dict[str, str]]] = []
        for rule in self.rules:
            texts = [req.prompt, *req.context]
            if rule["output_schema"] != schema or rule["tools"] != [tool.name for tool in req.tools] or len(rule["input"]) != len(texts):
                continue
            slots: dict[str, str] = {}
            for pattern, text in zip(rule["input"], texts):
                part = match(pattern, text, rule["limits"])
                if part is None:
                    break
                slots |= part
            else:
                found.append((rule, slots))
        if len(found) > 1 and any(rule["calls"] or _answer(rule, slots) != _answer(*found[0]) for rule, slots in found):
            return None
        return found[0] if found else None

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        chosen = self.choose(req)
        if chosen is None:
            return await self._ask(req, invoke, "no rule covers this input")
        return await self._follow(req, {"rule": self.rules.index(chosen[0]), "slots": chosen[1], "next": 0}, {}, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        if "rule" in state:
            return await self._follow(req, state, decisions, invoke)
        other = self._other()
        assert other
        return _wrap(await other.resume(req, state["model"].encode("latin-1"), decisions, invoke))

    async def _ask(self, req: AgentRequest, invoke: Invoke, reason: str) -> AgentDone | AgentSuspended:
        if (other := self._other()) is None:
            raise Anomaly(f"{reason}, and the manifest has no runner")
        return _wrap(await other.start(req, invoke))

    async def _follow(self, req: AgentRequest, state: dict[str, Any], decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        rule, slots = self.rules[state["rule"]], state["slots"]
        mutating = {tool.name for tool in req.tools if tool.risk != "read"}
        for index, step in enumerate(rule["calls"][state["next"]:], state["next"]):
            call = ToolCall(f"rule-{index}", step["tool"], fill(step["args"], slots))
            if call.tool in mutating and call.id not in decisions:
                return AgentSuspended(json.dumps(state | {"next": index}).encode(), [call])
            result = text_of(await invoke(call))
            part = match(step["result"], result, rule["limits"], check=call.tool not in mutating)
            if part is None:
                if any(done["tool"] in mutating for done in rule["calls"][:index + 1]):
                    raise Anomaly(f"tool {call.tool} gave a result that no rule covers, after a change")
                return await self._ask(req, invoke, f"tool {call.tool} gave a result that no rule covers")
            slots |= part
        return AgentDone(_answer(rule, slots), "compiled rules", {})


def _answer(rule: Mapping[str, Any], slots: Slots) -> Any:
    return fill(rule["output"], slots)


def _wrap(result: AgentDone | AgentSuspended) -> AgentDone | AgentSuspended:
    if isinstance(result, AgentSuspended):
        return AgentSuspended(json.dumps({"model": result.continuation.decode("latin-1")}).encode(), result.pending)
    return result
