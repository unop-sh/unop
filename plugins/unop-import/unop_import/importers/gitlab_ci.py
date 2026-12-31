"""GitLab CI: a .gitlab-ci.yml file."""

import re
from collections.abc import Iterable
from typing import Any

from ..draft import Draft
from ..expressions import comparison, literal
from ..ir import VARS, Condition, Logic, Manual, Ref, Step, Unknown, Value

GLOBAL = {"stages", "variables", "default", "include", "workflow", "image", "services", "cache", "before_script", "after_script", "spec", "pages"}
WORK = ("script", "trigger", "run")


def detect(data: Any) -> bool:
    jobs = [row for name, row in data.items() if name not in GLOBAL and isinstance(row, dict)]
    return "jobs" not in data and "apiVersion" not in data and any(any(key in row for key in WORK) for row in jobs)


def split(data: Any) -> Iterable[tuple[str, Any]]:
    return [("", data)]


def read(data: Any, draft: Draft) -> None:
    for name, value in (data.get("variables") or {}).items():
        value = value.get("value", "example") if isinstance(value, dict) else value
        draft.flow.vars[str(name)] = draft.scrub.text(str(value), "variables", str(name)).replace("[REMOVED]", "example")
    for key in ("include", "workflow", "services", "cache"):
        if key in data:
            why = "Other files are a part of this pipeline. Import them too" if key == "include" else f"The key {key} has no equal in unop"
            draft.manual(draft.node(key, key), why, data[key], step=False)
    default = {key: data[key] for key in ("before_script", "after_script", "image") if key in data} | (data.get("default") or {})
    rows = {name: _extended(data, name, 0) for name, row in data.items() if name not in GLOBAL and isinstance(row, dict)}
    for name in [name for name in rows if name.startswith(".")]:
        draft.part(draft.node(name, "template"), "a template. Its keys are in the jobs that use it")
    jobs = {name: {**default, **row} for name, row in rows.items() if not name.startswith(".") and any(key in row for key in WORK)}
    stages = list(data.get("stages") or ["build", "test", "deploy"])
    stages = [".pre", *(stage for stage in stages if stage not in (".pre", ".post")), ".post"]
    ways = {name: _job(draft, name, job) for name, job in jobs.items()}
    trigger = draft.trigger(draft.node("pipeline", "pipeline"), "webhook", "a GitLab webhook for a push or a merge request")
    before: list[str] = []
    for stage in stages:
        names = [name for name, job in jobs.items() if str(job.get("stage", "test")) == stage]
        if not names:
            continue
        later = [name for name in names if jobs[name].get("needs") is None]
        sources = [end for name in before for end in ways[name][1]]
        if len(sources) > 1 and len(later) > 1:  # each job of a stage waits for all jobs of the stage before
            join = draft.step(draft.node(f"stage {stage}", "stage"), "join")
            for end, case in sources:
                draft.link(end, join, case)
            sources = [(join, None)]
        for name in names:
            needs = jobs[name].get("needs")
            if needs is None:
                own = sources
            else:
                own = [end for need in needs for end in ways.get(str(need.get("job") if isinstance(need, dict) else need), ([], []))[1]]
            for end, case in own:
                for step in ways[name][0]:
                    draft.link(end, step, case)
            if not own:
                trigger.first += [step.id for step in ways[name][0]]
        before = names


def _extended(data: Any, name: str, level: int) -> dict[str, Any]:
    """The job with the keys of its templates."""
    row = data.get(name)
    if not isinstance(row, dict) or level > 10:
        return {}
    found: dict[str, Any] = {}
    parents = row.get("extends") or []
    for parent in [parents] if isinstance(parents, str) else parents:
        found = _merge(found, _extended(data, parent, level + 1))
    done: dict[str, Any] = _merge(found, {key: value for key, value in row.items() if key != "extends"})
    return done


def _merge(old: Any, new: Any) -> Any:
    return {**old, **{key: _merge(old.get(key), value) if isinstance(value, dict) and isinstance(old.get(key), dict) else value for key, value in new.items()}}


def _lines(value: Any) -> list[str]:
    if isinstance(value, list):
        return [line for item in value for line in _lines(item)]
    return [str(value)] if value is not None else []


def _job(draft: Draft, name: str, job: dict[str, Any]) -> tuple[list[Step], list[tuple[Step, str | None]]]:
    steps: list[tuple[Step, str | None]] = []

    def add(step: Step | None, case: str | None = None) -> None:
        if step:
            if steps:
                draft.link(steps[-1][0], step, steps[-1][1])
            steps.append((step, case))

    node = draft.node(name, "job")
    conditions = [str(row["if"]) for row in job.get("rules") or [] if isinstance(row, dict) and "if" in row and row.get("when") != "never"]
    never = [str(row["if"]) for row in job.get("rules") or [] if isinstance(row, dict) and "if" in row and row.get("when") == "never"]
    always = any(isinstance(row, dict) and "if" not in row and row.get("when", "on_success") not in ("never", "manual") for row in job.get("rules") or [])
    tests: list[Condition] = []
    if conditions and not always:
        found = [_condition(source) for source in conditions]
        tests.append(found[0] if len(found) == 1 else Logic("or", tuple(found)))
    tests += [Logic("not", (_condition(source),)) for source in never]
    only = job.get("only")
    refs = (only.get("refs") if isinstance(only, dict) else only) if only else None
    if refs:
        refs = [refs] if isinstance(refs, str) else refs
        from ..ir import Test

        found = [Test("==", _variable("CI_COMMIT_REF_NAME"), str(ref)) for ref in refs]
        tests.append(found[0] if len(found) == 1 else Logic("or", tuple(found)))
    if tests:
        add(draft.step(draft.node(f"{name}: rules", "rules"), "choose", cases=[("true", tests[0] if len(tests) == 1 else Logic("and", tuple(tests)))]), "true")
    if job.get("when") == "manual" or any(isinstance(row, dict) and row.get("when") == "manual" for row in job.get("rules") or []):
        step = draft.step(draft.node(f"{name}: manual job", "when: manual"), "approve", prompt=f"Start the job {node.label}?")
        step.cases = [("granted", True), ("denied", True)]
        add(step, "granted")
    for key, given in (job.get("secrets") or {}).items():
        vault = given.get("vault") if isinstance(given, dict) else None
        place = _vault(vault)
        draft.scrub.fields[(node.label, str(key))] = place
        draft.flow.manual_items.append(Manual(node.label, f"The job gets the secret {key} from Vault. In unop, a connection gets it with secret_ref = \"{place}\", and never a script"))
    for key, why in (("image", "The source runs this job in a container image"), ("services", "The source starts service containers"), ("artifacts", "The files of this job stay on your server"),
                     ("parallel", "The source starts this job several times. unop runs it one time"), ("retry", "The source repeats this job after an error"), ("allow_failure", "The source ignores an error of this job. In unop, a failed step stops the run"),
                     ("after_script", "A script after the job, also after an error"), ("environment", "The environment of the source"), ("except", "The source does not run this job for some branches"), ("variables", "The job has variables. Set them on your server")):
        if job.get(key):
            draft.flow.manual_items.append(Manual(node.label, why, str(draft.scrub.tree(job[key], node.label, key))))
    if "script" in job:
        step = draft.command(node, "\n".join([*_lines(job.get("before_script")), *_lines(job["script"])]), sign=("\0", "\0"))
        used = [item for item in dict.fromkeys(re.findall(r"\$\{?([A-Z][A-Z0-9_]+)", step.fields if isinstance(step.fields, str) else ""))]
        if used:
            draft.flow.manual_items.append(Manual(node.label, f"The script needs these variables on your server: {', '.join(used)}"))
        add(step)
    else:
        add(draft.manual(node, "A pipeline of a different project. Start it with a request to its API", job.get("trigger")))
    return [steps[0][0]], [steps[-1]]


def _vault(given: Any) -> str:
    """production/db/password@ops -> vault://ops/data/production/db#password"""
    if isinstance(given, str):
        path, _, engine = given.partition("@")
        place, _, field = path.rpartition("/")
        return f"vault://{engine or 'kv-v2'}/data/{place}#{field}"
    if isinstance(given, dict):
        return f"vault://{(given.get('engine') or {}).get('path', 'kv-v2')}/data/{given.get('path', 'path')}#{given.get('field', 'value')}"
    return "vault://secret/data/path#field"


def _variable(name: str) -> Ref:
    return Ref((VARS,), (name,))


def _condition(source: str) -> Condition:
    def resolve(part: str) -> Value:
        value = literal(part)
        if value is not ...:
            return value  # type: ignore[no-any-return]
        match = re.fullmatch(r"\$\{?(\w+)\}?", part.strip())
        return _variable(match[1]) if match else Unknown(part)

    return comparison(source, resolve)
