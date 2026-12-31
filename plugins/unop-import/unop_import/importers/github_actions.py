"""GitHub Actions: a file of .github/workflows."""

from collections.abc import Iterable
from typing import Any

from ..draft import Draft
from ..expressions import comparison, dotted, literal
from ..ir import EVENT, VARS, Condition, Manual, Ref, Step, Test, Unknown, Value

SIGN = ("${{", "}}")


def detect(data: Any) -> bool:
    return isinstance(data.get("jobs"), dict) and "on" in data and all("steps" in job or "uses" in job for job in data["jobs"].values())


def split(data: Any) -> Iterable[tuple[str, Any]]:
    return [(str(data.get("name") or ""), data)]


def read(data: Any, draft: Draft) -> None:
    jobs = data["jobs"]
    ends: dict[str, list[tuple[Step, str | None]]] = {}
    starts: dict[str, list[Step]] = {}
    environment = data.get("env") or {}
    for name, value in environment.items():
        if not isinstance(value, str) or "${{" not in value:
            draft.flow.vars[str(name)] = draft.scrub.text(str(value), "env", str(name))
    for name, job in jobs.items():
        node = draft.node(job.get("name") or name, "job")
        for key, why in (("strategy", "The matrix of the source starts this job several times. unop runs it one time"), ("container", "The source runs this job in a container"), ("services", "The source starts service containers"),
                         ("env", "The job has variables. Set them on your server"), ("outputs", "The job has outputs. In unop, use the output of the step"), ("defaults", "The job has its own shell or directory"),
                         ("timeout-minutes", None), ("continue-on-error", "The source ignores an error of this job. In unop, a failed step stops the run")):
            if key in job and why:
                draft.flow.manual_items.append(Manual(node.label, why, str(draft.scrub.tree(job[key], node.label, key))))
        steps: list[tuple[Step, str | None]] = []
        first: list[Step] = []

        def add(step: Step | None, case: str | None = None) -> None:
            if step:
                for end, way in steps:
                    draft.link(end, step, way)
                steps[:] = [(step, case)]
                first.append(step)

        def skip(condition: Step) -> None:
            """The next step also runs if this condition is false."""
            steps.append((condition, "false"))

        resolve = _resolver(draft, name)
        if job.get("if") not in (None, ""):
            add(draft.step(draft.node(f"{node.label}: condition", "if"), "choose", cases=[("true", _condition(job["if"], resolve))]), "true")
        if environments := job.get("environment"):
            label = environments.get("name") if isinstance(environments, dict) else environments
            step = draft.step(draft.node(f"{node.label}: environment {label}", "environment"), "approve", prompt=f"Start the job {node.label} for the environment {draft.scrub.text(str(label), node.label)}?")
            step.cases = [("granted", True), ("denied", True)]
            add(step, "granted")
        if "uses" in job:
            add(draft.manual(node, "A workflow of a different file. Import it too, then call it with ctx.subflow", job))
        else:
            for number, row in enumerate(job.get("steps") or [], 1):
                _step(draft, name, number, row, add, skip, resolve)
            draft.part(node, f"{len(job.get('steps') or [])} steps")
        ends[name], starts[name] = list(steps), first[:1]
    waits = {name: [job["needs"]] if isinstance(job.get("needs"), str) else list(job.get("needs") or []) for name, job in jobs.items()}
    for name, needs in waits.items():
        for need in needs:
            for end, case in ends.get(need, []):
                for step in starts[name]:
                    draft.link(end, step, case)
    first_steps = [step.id for name, needs in waits.items() if not needs for step in starts[name]]
    events = data["on"]
    for event, given in (events.items() if isinstance(events, dict) else [(item, None) for item in (events if isinstance(events, list) else [events])]):
        for row in given if event == "schedule" and isinstance(given, list) else [given]:
            node = draft.node(f"on {event}", str(event))
            if event == "schedule" and isinstance(row, dict):
                trigger = draft.trigger(node, "cron", str(row.get("cron")), str(row.get("cron")))
            elif event in ("workflow_dispatch", "workflow_call"):
                trigger = draft.trigger(node, "manual", "a person or a different workflow starts it")
                for key, item in ((given or {}).get("inputs") or {}).items():
                    draft.flow.vars[str(key)] = draft.scrub.text(str((item or {}).get("default") or "example"), "inputs", str(key))
            else:
                trigger = draft.trigger(node, "webhook", f"a GitHub webhook for {event}" + (f" with the filter {given}" if given else ""))
            trigger.first = first_steps


def _step(draft: Draft, job: str, number: int, row: dict[str, Any], add: Any, skip: Any, resolve: Any) -> None:
    label = row.get("name") or (str(row["uses"]).partition("@")[0] if "uses" in row else str(row.get("run", "")).strip().splitlines()[0][:40] if str(row.get("run", "")).strip() else f"{job} {number}")
    key = (job, row["id"]) if "id" in row else None
    choose = None
    if row.get("if") not in (None, ""):
        condition = _condition(row["if"], resolve)
        if condition is not True:
            choose = draft.step(draft.node(f"{label}: condition", "if"), "choose", cases=[("true", condition), ("false", True)])
            add(choose, "true")
    node = draft.node(label, "run" if "run" in row else str(row.get("uses", "step")), key)
    for name, value in (row.get("env") or {}).items():
        draft.flow.manual_items.append(Manual(node.label, f"The script needs the variable {name} on your server", str(draft.scrub.text(str(value), node.label, str(name)))))
    if "run" in row:
        add(draft.command(node, str(row["run"]), sign=SIGN))
        if choose:
            skip(choose)
        return
    why = "It gets the files of the repository. Do this on your server, for example with git clone" if str(row.get("uses")).startswith("actions/checkout") else \
        "It prepares a tool. Install it on your server" if str(row.get("uses")).startswith("actions/setup-") else "An action of the GitHub marketplace. Its code runs only there"
    add(draft.manual(node, why, row.get("with")))
    if choose:
        skip(choose)


def _resolver(draft: Draft, job: str) -> Any:
    def resolve(source: str) -> Value:
        source = source.strip().removeprefix("${{").removesuffix("}}").strip()
        value = literal(source)
        path = dotted(source) if value is ... else None
        if value is not ...:
            return value  # type: ignore[no-any-return]
        match path:
            case ("github", "event", *rest):
                return Ref((EVENT,), tuple(rest))
            case ("github", str() as name):
                return Ref((EVENT,), (name,))
            case ("env" | "vars" | "inputs", str() as name):
                draft.flow.vars.setdefault(name, "example")
                return Ref((VARS,), (name,))
        return Unknown(source)

    return resolve


def _condition(raw: Any, resolve: Any) -> Condition:
    source = str(raw).strip()
    source = source.removeprefix("${{").removesuffix("}}").strip() if source.startswith("${{") and source.count("${{") == 1 else source

    def words(name: str, args: list[str]) -> Condition | None:
        if name == "success" and not args:
            return True
        if name in ("contains", "startsWith", "endsWith") and len(args) == 2:
            left, right = (resolve(item) for item in args)
            return Test({"contains": "contains", "startsWith": "starts", "endsWith": "ends"}[name], left, right)  # type: ignore[arg-type]
        return None

    return comparison(source, resolve, words)


