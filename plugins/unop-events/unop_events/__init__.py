"""EventSink: send selected events of a run to one HTTP endpoint."""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any, Literal
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Json, Request
from unop.defaults.approval import added_driver
from unop.defaults.http import HttpDriver
from unop.defaults.secrets import LocalSecretProvider, Redactor

ALIASES = {"approval.requested": ("call.WAITING_APPROVAL",), "step.failed": ("attempt.FAILED_CLEAN", "attempt.FAILED_DIRTY")}
DEFAULT = ("approval.requested", "step.failed", "run.FAILED", "control.kill")
TITLES = {"approval.requested": "Approval needed", "step.failed": "Step failed", "run.FAILED": "Run failed", "control.kill": "Run stopped"}
MAX_TEXT = 1500  # Discord accepts 2000 characters
TIMEOUT_S = 4.0  # the kernel gives a sink 10 s for one event
WAIT_S = 1.0


class SendFailed(Exception):
    """The endpoint did not accept the event. The text has no secret."""


class HttpSink:
    """events = ["http"] with the table [plugins.http]. The constructor sends nothing and reads no secret."""

    def __init__(self, *, url: str, format: Literal["json", "slack", "discord", "ntfy"] = "json",
                 events: Sequence[str] = DEFAULT, secret_ref: str | None = None, allow_private_network: bool = False,
                 allow_insecure_http: bool = False) -> None:
        if format not in FORMATS:
            raise ValueError(f"format must be one of {', '.join(FORMATS)}")
        if isinstance(events, str) or not all(isinstance(name, str) for name in events):
            raise ValueError("events must be a list of event names")
        if secret_ref is not None and not secret_ref.startswith(("env://", "file://")):
            raise ValueError("secret_ref must be env://NAME or file:///path")
        if not url.startswith(("https://", "http://", "env://", "file://")):
            raise ValueError("url must be an http or https address, or env://NAME or file:///path that has the address")
        self._url, self._format, self._events, self._ref = url, format, tuple(events), secret_ref
        self._insecure = allow_insecure_http  # the secret can go over http: only for a network that you trust
        self._driver = HttpDriver(allow_private_network=allow_private_network, allow_insecure_http=allow_insecure_http)

    def _name(self, type_: str) -> str | None:
        """Return the name under which the user selected this event."""
        for name in self._events:
            if type_ in ALIASES.get(name, ()) or fnmatchcase(type_, name):
                return next((alias for alias, types in ALIASES.items() if type_ in types), type_)
        return None

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        name = self._name(event_type)
        if name is None:
            return
        secrets = LocalSecretProvider()
        hidden = []
        url = self._url
        if not url.startswith("http"):
            url = secrets.resolve(url, origin="")
            hidden += [url, urlsplit(url).path]  # the address of a Slack or Discord webhook is a secret
        secret = secrets.resolve(self._ref, origin=url) if self._ref else None
        if secret:
            hidden += [secret, secret.partition(" ")[2]]
        redact = Redactor(item for item in hidden if item not in ("", "/")).redact
        if urlsplit(url).scheme == "http" and hidden and not self._insecure and not self._loopback(url):
            raise SendFailed("a secret needs an https address. For your own network, the operator can set allow_insecure_http = true"
                             " in [plugins.http] of policy.toml")
        address, body = FORMATS[self._format](url, _event(seq, name, payload, redact))
        request = Request("events", "POST", address, {"json": body})
        problem = ""
        for wait in (WAIT_S, None):
            try:
                reply = await self._driver.send(self._driver.canonicalize(request), secret, f"{payload.get('run_id')}-{seq}", TIMEOUT_S)
            except BlockedRequest as error:
                raise SendFailed(f"{redact(str(error))}. For your own network, the operator can set allow_private_network = true"
                                 " in [plugins.http] of policy.toml") from None
            if reply.effect == "applied":
                return
            problem = f"status {reply.status}" if reply.status else redact(str(reply.body))
            if wait is None or (reply.status and reply.status < 500 and reply.status != 429):
                break
            await asyncio.sleep(wait)
        raise SendFailed(f"the endpoint did not accept the event: {problem}")

    @staticmethod
    def _loopback(url: str) -> bool:
        return urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


def _event(seq: int, name: str, payload: Mapping[str, Json], redact: Callable[[str], str]) -> dict[str, Any]:
    """Keep the operation and the target of a request. Its arguments can have personal data, and they stay in the journal."""
    request = payload.get("request")
    action = f"{request['op']} {request['target']}" if isinstance(request, dict) else None
    found: dict[str, Any] = {key: payload.get(key) for key in ("run_id", "workflow", "step", "approval", "error", "at")}
    clean = {key: redact(value)[:MAX_TEXT] if isinstance(value, str) else value for key, value in (found | {"action": action}).items()}
    driver = added_driver(request)
    return {"event": name, "seq": seq, **clean, **({} if driver is None else {"driver": redact(driver)[:MAX_TEXT]})}


def _text(event: Mapping[str, Any]) -> str:
    lines = [f"Workflow: {event['workflow']}" + (f", step {event['step']}" if event["step"] else "")]
    lines += [f"{label}: {event[key]}" for label, key in (("Action", "action"), ("Error", "error"), ("Run", "run_id")) if event[key]]
    if event["event"] == "approval.requested" and event["approval"]:
        lines.append(f"To approve: {'' if 'driver' in event else f'unop approve {event['approval']} && '}unop resume {event['run_id']}")
    return "\n".join(line[:MAX_TEXT // 2] for line in lines)[:MAX_TEXT]


def _title(event: Mapping[str, Any]) -> str:
    return TITLES.get(event["event"], event["event"])


def _slack(url: str, event: Mapping[str, Any]) -> tuple[str, Json]:
    text = f"{_title(event)}\n{_text(event)}"  # an escaped text cannot mention a person or a channel
    return url, {"text": text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")}


def _discord(url: str, event: Mapping[str, Any]) -> tuple[str, Json]:
    return url, {"content": f"{_title(event)}\n{_text(event)}", "allowed_mentions": {"parse": []}}


def _ntfy(url: str, event: Mapping[str, Any]) -> tuple[str, Json]:
    """ntfy reads JSON at its root address only. The topic is the path of the configured address."""
    root, _, topic = url.rstrip("/").rpartition("/")
    if urlsplit(url).path in ("", "/"):
        raise SendFailed("the ntfy address needs a topic: https://ntfy.sh/<topic>")
    return f"{root}/", {"topic": topic, "title": _title(event), "message": _text(event),
                        "priority": 4 if event["event"] in TITLES else 3}


FORMATS: dict[str, Callable[[str, Mapping[str, Any]], tuple[str, Any]]] = {
    "json": lambda url, event: (url, dict(event)), "slack": _slack, "discord": _discord, "ntfy": _ntfy}
