"""The importers, one for each format. detect() looks only at the form of the data, and each importer reads data and never code."""

import json
import re
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

import yaml

from ..draft import Draft
from ..ir import ImportProblem, WorkflowIR
from . import argo, asl, datadog, github_actions, gitlab_ci, jira, make, n8n, postman, power_automate, zapier, zendesk

MAX_FILE = 32 * 1024 * 1024
MAX_ALIASES = 200
MAX_DEPTH = 100


class Format(NamedTuple):
    name: str
    title: str
    files: str
    detect: Callable[[Any], bool]
    split: Callable[[Any], Iterable[tuple[str, Any]]]  # one file can have several workflows
    read: Callable[[Any, Draft], None]


FORMATS = {row.name: row for row in (
    Format("n8n", "n8n", ".json", n8n.detect, n8n.split, n8n.read),
    Format("jira", "Jira Automation", ".json", jira.detect, jira.split, jira.read),
    Format("make", "Make (Integromat) blueprint", ".json", make.detect, make.split, make.read),
    Format("zapier", "Zapier", ".json", zapier.detect, zapier.split, zapier.read),
    Format("power-automate", "Microsoft Power Automate and Azure Logic Apps", ".json", power_automate.detect, power_automate.split, power_automate.read),
    Format("datadog", "Datadog Workflow Automation", ".json", datadog.detect, datadog.split, datadog.read),
    Format("github-actions", "GitHub Actions", ".yml", github_actions.detect, github_actions.split, github_actions.read),
    Format("gitlab-ci", "GitLab CI", ".yml", gitlab_ci.detect, gitlab_ci.split, gitlab_ci.read),
    Format("postman", "Postman Collection v2.1", ".json", postman.detect, postman.split, postman.read),
    Format("argo", "Argo Workflows", ".yaml", argo.detect, argo.split, argo.read),
    Format("aws-step-functions", "AWS Step Functions (Amazon States Language)", ".json", asl.detect, asl.split, asl.read),
    Format("zendesk", "Zendesk triggers and automations", ".json", zendesk.detect, zendesk.split, zendesk.read),
)}


class _Loader(yaml.SafeLoader):
    """yaml.SafeLoader without aliases that make a small file very large, and with "on" as a text: GitHub Actions has a key with this name."""

    aliases = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.events.AliasEvent):
            self.aliases += 1
            if self.aliases > MAX_ALIASES:
                raise yaml.YAMLError(f"more than {MAX_ALIASES} aliases")
        return super().compose_node(parent, index)


_Loader.yaml_implicit_resolvers = {key: [(tag, pattern) for tag, pattern in rows if tag not in ("tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp")] for key, rows in yaml.SafeLoader.yaml_implicit_resolvers.items()}
_Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))


class _Reference(list[Any]):
    """!reference [job, script] of GitLab."""


_Loader.add_constructor("!reference", lambda loader, node: _Reference(loader.construct_sequence(node, deep=True)))  # type: ignore[arg-type]


def load(raw: bytes, name: str) -> list[Any]:
    """The JSON or YAML documents of a file. Nothing in the file can start code."""
    if len(raw) > MAX_FILE:
        raise ImportProblem(f"{name} is larger than {MAX_FILE // 1024 // 1024} MB")
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportProblem(f"{name} is not a UTF-8 text") from None
    try:
        if content.lstrip()[:1] in ("{", "["):
            try:
                documents = [json.loads(content)]
            except ValueError:
                documents = list(yaml.load_all(content, _Loader))  # noqa: S506  a SafeLoader. YAML with {{ }} at the start
        else:
            documents = list(yaml.load_all(content, _Loader))  # noqa: S506  a SafeLoader
        for document in documents:
            _measure(document, 10 * len(content) + 100_000)  # without aliases, a document is never larger than its text
    except (ValueError, yaml.YAMLError, RecursionError) as error:
        place = getattr(error, "problem_mark", None)
        raise ImportProblem(f"{name} is not valid JSON or YAML" + (f", line {place.line + 1}" if place else "") + f": {type(error).__name__}") from None
    return [document for document in documents if document is not None]


def _measure(value: Any, room: int, level: int = 0) -> int:
    """The room that is left after the value. An alias counts each time: *a in ten lists of ten lists is one object, but the importers read all its copies."""
    if level > MAX_DEPTH:
        raise ValueError("too deep")
    room -= len(value) + 1 if isinstance(value, (str, bytes)) else 1
    if room < 0:
        raise ImportProblem("the aliases (*name) of this YAML file make it too large. Write the values without aliases")
    for item in (*value, *value.values()) if isinstance(value, dict) else value if isinstance(value, (list, tuple, set)) else ():
        room = _measure(item, room, level + 1)
    return room


def detect(document: Any) -> str | None:
    """The name of the format, or None. The formats have different top-level keys, thus only one fits."""
    return next((row.name for row in FORMATS.values() if _safe(row.detect, document)), None)


def _safe(check: Callable[[Any], bool], document: Any) -> bool:
    try:
        return bool(check(document))
    except (AttributeError, KeyError, TypeError, IndexError):
        return False


def convert(raw: bytes, file: str, chosen: str = "auto") -> list[tuple[WorkflowIR, Draft]]:
    """All workflows of one file."""
    if chosen != "auto" and chosen not in FORMATS:
        raise ImportProblem(f"no format {chosen}. The formats are {', '.join(FORMATS)}")
    found = []
    for document in load(raw, file):
        name = detect(document) if chosen == "auto" else chosen
        if name is None:
            raise ImportProblem(f"{file} has none of the known formats. Name one with --from: {', '.join(FORMATS)}")
        format = FORMATS[name]
        try:
            for title, part in format.split(document):
                draft = Draft(title or file.rpartition(".")[0], name)
                format.read(part, draft)
                found.append((draft.finish(), draft))
        except (AttributeError, KeyError, TypeError, IndexError, ValueError) as error:  # the file does not have the form of its format
            raise ImportProblem(f"{file} is not a valid file of {format.title}: {type(error).__name__}") from error
    if not found:
        raise ImportProblem(f"{file} has no workflow")
    return found
