import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from unop import plugins
from unop.contracts import AgentDone, AgentRequest, AgentSuspended, RunnerCapabilities, RunnerSpec, ToolCall, ToolSpec
from unop_router import RouterRunner

SAVE = ToolSpec("save", {}, "mutate", "undo")
READ = ToolSpec("look", {}, "read", None)
calls: list[str] = []


class Answer(BaseModel):
    text: str
    confidence: float = 1


class Fake:
    """plan: a list of answers. An exception is raised, a ToolCall waits or runs, and another value is the output."""

    def __init__(self, *, plan: list[Any], resume: str = "native", level: str = "strict") -> None:
        self.plan, self.capabilities = plan, RunnerCapabilities(level, True, resume)  # type: ignore[arg-type]

    def spec(self, model: str | None) -> RunnerSpec:
        return RunnerSpec("fake", "7", model or "default", {}, self.capabilities)

    async def start(self, req: AgentRequest, invoke: Any) -> Any:
        calls.append(req.spec.model)
        return await self._go(0, invoke)

    async def resume(self, req: AgentRequest, continuation: bytes, decisions: Mapping[str, bool], invoke: Any) -> Any:
        calls.append(f"{req.spec.model} again")
        number = int(continuation)
        await invoke(self.plan[number])
        return await self._go(number + 1, invoke)

    async def _go(self, number: int, invoke: Any) -> Any:
        for index, item in enumerate(self.plan[number:], number):
            if isinstance(item, Exception):
                raise item
            if isinstance(item, ToolCall) and item.tool == "save":
                return AgentSuspended(str(index).encode(), [item])
            if isinstance(item, ToolCall):
                await invoke(item)
            else:
                return AgentDone(item, "served", {"input_tokens": 1_000_000, "output_tokens": 100_000})


@pytest.fixture(autouse=True)
def fake(monkeypatch: pytest.MonkeyPatch) -> None:
    calls.clear()
    monkeypatch.setattr(plugins, "load", lambda name: Fake)


def route(model: str, *plan: Any, **more: Any) -> dict[str, Any]:
    settings = {"plan": list(plan)} | {key: more.pop(key) for key in ("resume", "level") if key in more}
    return {"runner": "fake", "model": model, "settings": settings, **more}


async def invoke(call: ToolCall) -> Any:
    return "ok"


def request(runner: RouterRunner, model: str | None = None) -> AgentRequest:
    return AgentRequest("p", [], Answer, [SAVE, READ], runner.spec(model))


def ask(runner: RouterRunner, function: Any = invoke, model: str | None = None) -> Any:
    return asyncio.run(runner.start(request(runner, model), function))


GOOD, UNSURE = {"text": "a", "confidence": 0.9}, {"text": "b", "confidence": 0.2}


@pytest.mark.parametrize("bad", [ValueError("no JSON"), {"wrong": 1}, UNSURE, OSError("no connection")])
def test_the_next_route_answers_after_a_bad_answer(bad: Any) -> None:
    done = ask(RouterRunner(routes=[route("small", bad), route("large", GOOD)], min_confidence=0.7))
    assert done.output == GOOD and calls == ["small", "large"]
    assert done.usage["input_tokens"] == (2_000_000 if isinstance(bad, dict) else 1_000_000)


def test_a_good_answer_needs_one_route_and_the_last_route_is_final() -> None:
    assert ask(RouterRunner(routes=[route("small", GOOD), route("large", GOOD)], min_confidence=0.7)).output == GOOD and calls == ["small"]
    assert ask(RouterRunner(routes=[route("small", UNSURE)], min_confidence=0.7)).output == UNSURE
    with pytest.raises(RuntimeError, match="fake: ValueError: x. fake: the output does not match"):
        ask(RouterRunner(routes=[route("small", ValueError("x")), route("large", {})]))
    calls.clear()
    assert ask(RouterRunner(routes=[route("small", GOOD), route("large", GOOD)]), model="large").output == GOOD and calls == ["large"]
    with pytest.raises(ValueError, match="no route has the model"):
        RouterRunner(routes=[route("small", GOOD)]).spec("other")


def test_a_refused_tool_is_not_a_failure_of_the_model() -> None:
    async def refuse(call: ToolCall) -> Any:
        raise PermissionError("policy")

    with pytest.raises(PermissionError):
        ask(RouterRunner(routes=[route("small", ToolCall("1", "look", {})), route("large", GOOD)]), refuse)
    assert calls == ["small"]


def test_after_an_approved_change_no_other_model_starts() -> None:
    def go(*plan: Any) -> Any:
        routes = [route("small", ToolCall("1", "save", {}), *plan), route("large", GOOD)]
        waiting = ask(RouterRunner(routes=routes))
        assert isinstance(waiting, AgentSuspended) and waiting.pending[0].tool == "save"
        runner = RouterRunner(routes=routes)  # a new process
        return asyncio.run(runner.resume(request(runner), waiting.continuation, {"1": True}, invoke))

    assert go(GOOD).output == GOOD
    assert go({"wrong": 1}).output == {"wrong": 1}  # the kernel refuses it and undoes the step
    with pytest.raises(ValueError, match="late"):
        go(ValueError("late"))
    assert "large" not in calls


def test_the_daily_limit(tmp_path: Path) -> None:
    ledger = tmp_path / "spend.json"
    paid = {"input_usd": 1.0, "output_usd": 10.0}  # each call costs $2

    def go(*routes: Any, limit: float = 7) -> Any:
        return ask(RouterRunner(routes=list(routes), daily_usd=limit, ledger=str(ledger)))

    assert go(route("large", GOOD, **paid, max_usd=3)).output == GOOD
    assert list(json.loads(ledger.read_text())["items"].values()) == [2.0]
    with pytest.raises(RuntimeError):
        go(route("large", ValueError("x"), **paid, max_usd=3))  # unknown tokens: the reservation of $3 stays
    calls.clear()
    with pytest.raises(RuntimeError, match=r"\$5.0000 of \$7.00 is used"):
        go(route("large", GOOD, **paid, max_usd=3))
    assert calls == []
    assert go(route("large", GOOD, **paid, max_usd=3), route("free", GOOD)).output == GOOD and calls == ["free"]
    data = json.loads(ledger.read_text())
    ledger.write_text(json.dumps(data | {"day": "2000-01-01"}))
    assert go(route("large", GOOD, **paid, max_usd=3)).output == GOOD
    ledger.write_text("damaged")
    with pytest.raises(ValueError):
        go(route("large", GOOD, **paid, max_usd=3))


def test_wrong_settings_and_the_spec() -> None:
    for options, words in (({}, "routes"), ({"routes": [route("a", GOOD, resume="restart_step")]}, "cannot continue"),
                           ({"routes": [route("a", GOOD, input_usd=1)], "daily_usd": 1}, "max_usd"), ({"routes": [{"runner": "router"}]}, "cannot use the router")):
        with pytest.raises(ValueError, match=words):
            RouterRunner(**options)  # type: ignore[arg-type]
    spec = RouterRunner(routes=[route("a", GOOD), route("b", GOOD, level="best_effort")]).spec(None)
    assert spec.model == "a > b" and spec.capabilities == RunnerCapabilities("best_effort", True, "native")
    assert [item["model"] for item in spec.settings["routes"]] == ["a", "b"]  # type: ignore[union-attr, index, call-overload]
