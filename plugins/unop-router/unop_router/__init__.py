"""A runner that tries the routes in order. It uses the next route after a failure, a wrong output, or a low confidence."""

import base64
import contextlib
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import TypeAdapter
from unop import locks, plugins
from unop.contracts import AgentDone, AgentRequest, AgentRunner, AgentSuspended, Invoke, Json, RunnerCapabilities, RunnerSpec, ToolCall

MILLION = 1_000_000
TRUST = {"strict": 2, "best_effort": 1, "none": 0}


class DailyLimit(Exception):
    """The route can cost more than the rest of the money for this day."""


class Route(NamedTuple):
    name: str
    runner: AgentRunner
    model: str | None
    input_usd: float  # for a million tokens
    output_usd: float
    max_usd: float  # the most that one agent call can cost

    @property
    def paid(self) -> bool:
        return bool(self.input_usd or self.output_usd or self.max_usd)


def _route(runner: str, model: str | None = None, settings: Mapping[str, Any] = {}, input_usd: float = 0, output_usd: float = 0,
           max_usd: float = 0) -> Route:
    if runner == "router":
        raise ValueError("a route cannot use the router")
    if min(input_usd, output_usd, max_usd) < 0:
        raise ValueError("a price must be 0 or more")
    return Route(runner, plugins.load(f"runner:{runner}")(**settings), model, input_usd, output_usd, max_usd)


class Ledger:
    """The money of one UTC day. A call reserves its maximum before it starts, thus parallel runs cannot pass the limit together."""

    def __init__(self, path: Path, limit: float) -> None:
        self._path, self._limit = path, limit

    @contextlib.contextmanager
    def _open(self) -> Iterator[dict[str, float]]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600), "r+", encoding="utf-8") as file:
            locks.acquire(file)
            text = file.read()
            data = json.loads(text) if text else {}  # a damaged file stops each paid call
            today = time.strftime("%Y-%m-%d", time.gmtime())
            items = data["items"] if data.get("day") == today else {}
            yield items
            file.seek(0)
            file.write(json.dumps({"day": today, "items": items}))
            file.truncate()
            file.flush()
            os.fsync(file.fileno())

    def reserve(self, usd: float) -> str:
        with self._open() as items:
            spent = sum(items.values())
            if spent + usd > self._limit:
                raise DailyLimit(f"${spent:.4f} of ${self._limit:.2f} is used or reserved today, and this route can cost ${usd:.4f}")
            items[key := uuid.uuid4().hex] = usd
        return key

    def settle(self, key: str, usd: float) -> None:
        """Replace the reservation. After an error the tokens are unknown, thus the reservation stays."""
        with self._open() as items:
            items[key] = usd


class Guard:
    """The invoke function of one route. It remembers what the kernel must see again."""

    def __init__(self, req: AgentRequest, invoke: Invoke, changed: bool) -> None:
        self._invoke, self.changed, self.error = invoke, changed, None  # type: tuple[Invoke, bool, BaseException | None]
        self._mutating = {tool.name for tool in req.tools if tool.risk != "read"}

    async def __call__(self, call: ToolCall) -> Json:
        self.changed |= call.tool in self._mutating
        try:
            return await self._invoke(call)
        except BaseException as error:  # a refusal or an approval: not a failure of the model
            self.error = error
            raise


class RouterRunner:
    def __init__(self, *, routes: Sequence[Mapping[str, Any]] = (), daily_usd: float | None = None, min_confidence: float = 0,
                 confidence_field: str = "confidence", ledger: str = "~/.config/unop/router/spend.json") -> None:
        self._routes = [_route(**route) for route in routes]
        if not self._routes:
            raise ValueError("set [[plugins.router.routes]]")
        for route in self._routes:
            if route.runner.spec(route.model).capabilities.mid_step_resume != "native":
                raise ValueError(f"runner {route.name} cannot continue after an approval, thus it cannot be a route")
            if daily_usd is not None and route.paid and not route.max_usd:
                raise ValueError(f"route {route.name} needs max_usd: with daily_usd, a call reserves this amount before it starts")
        self._minimum, self._field = min_confidence, confidence_field
        self._ledger = Ledger(Path(ledger).expanduser(), daily_usd) if daily_usd is not None else None

    def spec(self, model: str | None) -> RunnerSpec:
        specs = [route.runner.spec(route.model) for route in self._routes]
        if model and model not in [spec.model for spec in specs]:
            raise ValueError(f"no route has the model {model}. Remove the key model from the workflow, or add a route")
        weakest = min((spec.capabilities.structured_outputs for spec in specs), key=lambda name: TRUST[name])
        routes: list[Json] = [{"adapter": spec.adapter, "version": spec.version, "model": spec.model, "settings": dict(spec.settings)} for spec in specs]
        settings: dict[str, Json] = {"routes": routes, "min_confidence": self._minimum, "confidence_field": self._field}
        return RunnerSpec("router", "1", model or " > ".join(spec.model for spec in specs), settings,
                          RunnerCapabilities(weakest, all(spec.capabilities.code_mode for spec in specs), "native"))

    async def start(self, req: AgentRequest, invoke: Invoke) -> AgentDone | AgentSuspended:
        """The model of the workflow selects the first route. Without it, the first route of the table is first."""
        names = [route.runner.spec(route.model).model for route in self._routes]
        return await self._try(req, invoke, names.index(req.spec.model) if req.spec.model in names else 0, {}, [])

    async def _try(self, req: AgentRequest, invoke: Invoke, first: int, usage: dict[str, int], reasons: list[str]) -> AgentDone | AgentSuspended:
        for number in range(first, len(self._routes)):
            route = self._routes[number]
            try:
                key = self._ledger.reserve(route.max_usd) if self._ledger and route.paid else None
            except DailyLimit as error:
                reasons.append(f"{route.name}: {error}")
                continue
            state: dict[str, Any] = {"route": number, "key": key, "usage": usage, "reasons": reasons, "changed": False}
            result = await self._step(req, invoke, state, lambda own, guard: route.runner.start(own, guard))
            if result:
                return result
            usage = state["usage"]
        raise RuntimeError("no route gave an answer. " + ". ".join(reasons))

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Invoke) -> AgentDone | AgentSuspended:
        state = json.loads(continuation)
        data, runner = base64.b64decode(state.pop("data")), self._routes[state["route"]].runner
        state["changed"] |= any(decisions.values())
        result = await self._step(req, invoke, state, lambda own, guard: runner.resume(own, data, decisions, guard))
        return result or await self._try(req, invoke, state["route"] + 1, state["usage"], state["reasons"])

    async def _step(self, req: AgentRequest, invoke: Invoke, state: dict[str, Any],
                    call: Callable[[AgentRequest, Invoke], Awaitable[AgentDone | AgentSuspended]]) -> AgentDone | AgentSuspended | None:
        """Return None if the next route must try."""
        route, guard = self._routes[state["route"]], Guard(req, invoke, state["changed"])
        last = state["route"] == len(self._routes) - 1
        try:
            result = await call(req._replace(spec=route.runner.spec(route.model)), guard)
        except Exception as error:
            if guard.error or guard.changed:  # the next model would make the change again
                raise
            state["reasons"].append(f"{route.name}: {type(error).__name__}: {str(error)[:300]}")
            return None
        state["changed"] = guard.changed
        if isinstance(result, AgentSuspended):
            return AgentSuspended(json.dumps(state | {"data": base64.b64encode(result.continuation).decode()}).encode(), result.pending)
        if state["key"] and self._ledger:
            self._ledger.settle(state["key"], (result.usage.get("input_tokens", 0) * route.input_usd
                                               + result.usage.get("output_tokens", 0) * route.output_usd) / MILLION)
        state["usage"] = {name: state["usage"].get(name, 0) + result.usage.get(name, 0) for name in state["usage"].keys() | result.usage.keys()}
        reason = self._problem(req, result.output, last)
        if reason and not guard.changed:
            state["reasons"].append(f"{route.name}: {reason}")
            return None
        return result._replace(usage=state["usage"])  # after a change, the kernel validates a wrong output and undoes the step

    def _problem(self, req: AgentRequest, output: Any, last: bool) -> str | None:
        adapter = TypeAdapter[Any](req.output_type)
        try:
            value = adapter.dump_python(adapter.validate_python(output))
        except ValueError as error:
            return f"the output does not match the type: {str(error)[:300]}"
        confidence = value.get(self._field) if isinstance(value, dict) else None
        if not last and isinstance(confidence, (int, float)) and confidence < self._minimum:
            return f"{self._field} is {confidence}, less than {self._minimum}"
        return None
