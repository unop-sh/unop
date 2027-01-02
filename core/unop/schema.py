"""Configuration models, live JSON Schema, and commented TOML. The models are the one source of known keys."""

import ipaddress
import json
import re
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from .contracts import Json
from .hooks import HookTable
from .routes import RouteTable

type Gate = Literal["allow", "ask", "deny"]
type Topic = Literal["config", "connections", "policy"]


RESERVED_HEADERS = {"accept", "accept-encoding", "connection", "content-length", "content-type", "expect", "host", "idempotency-key",
                    "te", "trailer", "transfer-encoding", "upgrade"}
SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie"}
OVERRIDES = re.compile(r"x-(?:http-)?method(?:-override)?|x-original-(?:url|method)|x-rewrite-url", re.I)  # some servers then use a different method or path


# The kinds of plugins that core loads for a run or for the journal. Servers load other kinds, and these rules do not apply to them.
PLUGIN_KINDS = ("connection", "runner", "session", "secret", "trigger", "events", "tools", "approval", "executor", "storage", "archive", "compress", "folder", "pack", "oauth_presets")
KIND_ALIASES = {"isolation": "executor"}
BUILT_IN = {"connection:http", "runner:mock", "approval:terminal", "storage:sqlite", "secret:env", "secret:file", "secret:oauth", "compress:none", "compress:gzip", "compress:xz"}


def plugin_pattern(text: str) -> tuple[str, str]:
    """Split KIND:NAME or KIND:*. isolation is a different word for the kind executor."""
    match = re.fullmatch(r"([a-z][a-z0-9_]*):(\*|[A-Za-z0-9][A-Za-z0-9._-]*)", text, re.A)
    if match is None:
        raise ValueError(f"{text!r} is not a plugin. Write KIND:NAME, such as connection:ssh, or KIND:* for all plugins of a kind")
    kind = KIND_ALIASES.get(match[1], match[1])
    if kind not in PLUGIN_KINDS:
        raise ValueError(f"{text!r}: there is no kind {match[1]} for a run. The kinds are {', '.join(PLUGIN_KINDS)}")
    return kind, match[2]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Connection(Strict):
    type: str = Field("http", description="Connection type: http, or a plugin connection:<type>.")
    base_url: str = Field(description="Origin, and an optional path prefix.", examples=["https://api.example.com"])
    methods: list[str] = Field(description="Permitted HTTP methods.", examples=[["GET"]])
    paths: list[str] = Field(description="Permitted URL paths. * matches all characters.", examples=[["/v1/*"]])
    secret_ref: str | None = Field(None, description="env://NAME, file:///path, oauth://PROFILE, or the scheme of a plugin. Never a secret value.",
                                   examples=["env://API_TOKEN"])
    secret_header: str | None = Field(None, pattern=r"^[A-Za-z][A-Za-z0-9-]*$", description="HTTP header for the secret, without a"
                                      " change of its value. Default: Authorization, as a Bearer token.", examples=["X-Api-Key"])
    expect_content_type: str | None = Field(None, pattern=r"^[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+$", description="Media type of a good HTTP"
                                            " answer, without parameters. A 2xx answer with a body of a different type is no success.",
                                            examples=["application/json"])
    headers: dict[str, str] = Field({}, description="Fixed HTTP headers without a secret, such as the version of an API. An operator rule must have the same ones.",
                                    examples=[{"X-Api-Version": "2"}])
    gates: dict[str, Gate] = Field({}, description="Gate for each method. Only the operator can lower a gate.",
                                   examples=[{"POST": "ask"}])

    @field_validator("secret_header")
    @classmethod
    def _free_header(cls, value: str | None) -> str | None:
        if value and value.lower() in RESERVED_HEADERS:
            raise ValueError(f"unop sets the header {value}")
        return value

    @field_validator("headers")
    @classmethod
    def _fixed_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for name, text in value.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name) or not re.fullmatch(r"[!-~](?:[ -~]*[!-~])?", text):
                raise ValueError(f"header {name} is not plain text")
            if name.lower() in RESERVED_HEADERS or OVERRIDES.fullmatch(name):
                raise ValueError(f"header {name} is not permitted. unop sets the method, the path, and the format of a request")
            if name.lower() in SECRET_HEADERS or re.match(r"(?!https?:)[a-z][a-z0-9+.-]*://", text):
                raise ValueError(f"header {name}: write a secret as secret_ref and secret_header. All people can read headers")
        if len({name.lower() for name in value}) < len(value):
            raise ValueError("two headers have the same name")
        return value

    @model_validator(mode="after")
    def _http_only(self) -> "Connection":
        if self.headers and self.type != "http":
            raise ValueError("headers is only for type http")
        if (self.secret_header or "").lower() in {name.lower() for name in self.headers} - {""}:
            raise ValueError("headers and secret_header have the same name")
        if self.expect_content_type and self.type != "http":
            raise ValueError("expect_content_type is only for type http")
        return self


class UsedConnection(Strict):
    """A connection of a pack. Each other key of [connections.*] is optional here, and replaces the value of the pack."""

    model_config = ConfigDict(extra="allow", strict=True)
    use: str = Field(description="Name of the connection in a pack. This table can have a different name, and change some keys.", examples=["tickets"])


class OperatorConnection(Connection):
    allow_private_network: bool = Field(False, description="Permit private, loopback, and link-local addresses.")
    allow_insecure_http: bool = Field(False, description="Send the secret over http to a different computer. Only for a network that you trust.")


class Budget(Strict):
    max_tool_calls: int | None = Field(None, description="Maximum tool and connection calls in a run.", examples=[50])
    max_seconds: int | None = Field(None, description="Maximum duration of one run or resume command.", examples=[600])


class Limits(Strict):
    approval_ttl_s: int | None = Field(None, gt=0, description="Life of an approval in seconds. Default: 86400.", examples=[86400])
    request_timeout_s: int | None = Field(None, gt=0, description="Maximum duration of one request in seconds. Default: 30.", examples=[30])
    max_hook_depth: int | None = Field(None, gt=0, description="Maximum number of hooks that start each other. Default: 2.", examples=[2])


class WorkflowTable(Strict):
    name: str = Field(description="Workflow name in kebab-case.")


class WebhookTable(Strict):
    enabled: bool = Field(False, description="Start this workflow for a signed POST to unop-daemon. Each version needs an acceptance.")
    secret_ref: str = Field(pattern=r"^[a-z][a-z0-9+.-]*://.+", description="Secret for HMAC-SHA256: env://NAME, file:///path, or the scheme of a plugin.",
                            examples=["env://WEBHOOK_SECRET"])
    name: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]+$", description="Address: /hooks/<name>. Default: the workflow name.", examples=["disk-alert"])


class Shared(Strict):
    tools: list[str] = Field([], description="Tools that an agent can call.", examples=[["create_ticket"]])
    budget: Budget = Field(Budget(max_tool_calls=None, max_seconds=None), description="Limits. The smallest value of all layers applies.")
    limits: Limits = Field(Limits(), description="Limits of one action. An operator file can change a default. A workflow can only make it smaller.")  # type: ignore[call-arg]
    events: list[str] = Field([], description="Event sinks that get each journal event.", examples=[["my-sink"]])
    custom: dict[str, Any] = Field({}, description="Your own tables. unop does not read them.")
    plugins: dict[str, dict[str, Any]] = Field({}, description="[plugins.<name>]: constructor arguments of a plugin.")
    allowed_plugins: list[str] | None = Field(None, description="Only these plugins can load: KIND:NAME, or KIND:* for a kind. A narrower file cannot add one. Default: all.",
                                              examples=[["connection:ssh", "runner:*"]])
    denied_plugins: list[str] = Field([], description="These plugins cannot load, also if a different file allows them: KIND:NAME, or KIND:* for a kind.",
                                      examples=[["connection:ssh", "trigger:*"]])

    @field_validator("allowed_plugins", "denied_plugins")
    @classmethod
    def _plugin_patterns(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        for text in value or ():
            plugin_pattern(text)
            if info.field_name == "denied_plugins" and text in BUILT_IN:
                raise ValueError(f"{text!r} is a part of unop and not a plugin, thus this has no effect. Use the rules for connections")
        return value


class Config(Shared):
    """[tool.unop] in workflow.py, or config.toml."""

    name: str | None = Field(None, description="Workflow name in the inline manifest.")
    workflow: WorkflowTable | None = Field(None, description="Workflow table in config.toml.")
    runner: str | None = Field(None, description="Agent runner, if the script does not set one.", examples=["my-runner"])
    model: str | None = Field(None, description="Default model for the runner.", examples=["model-name"])
    session: str | None = Field(None, description="Session driver: supplies and stores agent context.", examples=["my-memory"])
    trigger: str | None = Field(None, description="Trigger for 'unop listen'.", examples=["my-schedule"])
    webhook: WebhookTable | None = Field(None, description="[webhook]: a signed POST to unop-daemon starts this workflow. Default: off.",
                                         examples=[{"enabled": True, "secret_ref": "env://WEBHOOK_SECRET"}])
    outputs: str = Field("outputs/{run_id}", description="Directory for ctx.output_path.")
    agent_dirs: list[str] | None = Field(None, description="Agent folders: rules, skills, agents, commands, hooks. Default: .agents.",
                                         examples=[[".agents"]])
    models: dict[str, str] = Field({}, description="[models]: model name in an agent folder = model of the runner.")
    hooks: list[HookTable] = Field([], description="[[hooks]]: commands, workflows, or questions at an event.")
    routes: list[RouteTable] = Field([], description="[[routes]]: the next step, selected by the output of a step.")
    subflows: dict[str, str] = Field({}, description="[subflows]: name = path of a workflow.py below this directory.")
    vars: dict[str, Any] = Field({}, description="Values for ctx.vars.", examples=[{"team": "ops"}])
    packs: list[str] = Field([], description="Connection packs: .toml files with [connections.*] for several workflows, or pack:NAME of a plugin.",
                             examples=[["packs/shared.toml"]])
    connections: dict[str, Connection] = Field({}, description="Connections that the workflow uses.")


class ConfigFile(Config):
    """Config as a person writes it. load() replaces each use = "NAME" with the connection of the pack."""

    connections: dict[str, Connection | UsedConnection] = Field({}, description="Connections that the workflow uses.")  # type: ignore[assignment]


class Retention(Strict):
    """Nothing is deleted without a command: 'unop journal archive' and 'unop journal prune' use these values."""

    hot_days: int = Field(90, ge=0, description="Days after its last event that a finished run stays in the journal. 0: no limit.")
    max_hot_bytes: int = Field(5 * 1024**3, ge=0, description="Size of the journal and its blobs. prune deletes the oldest finished runs above it. 0: no limit.")
    compression: str = Field("gzip", pattern=r"^[a-z0-9][a-z0-9-]*$", description="For archives and large payloads: none, gzip, xz, or a plugin compress:<name>.")
    archive_dir: str = Field(".runtime/archive", min_length=1, description="Directory of the archives. A relative path starts at the workspace.")
    archive: str | None = Field(None, description="Plugin archive:<name> that copies each archive to a different storage.")


CLI_NAME = r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$"


class Policy(Shared):
    """Operator policy: ~/.config/unop/policy.toml and /etc/unop/policy.toml."""

    connections: dict[str, OperatorConnection] = Field({}, description="Connections that workflows can use.")
    proxy_url: str | None = Field(None, description="HTTP CONNECT proxy for each HTTP connection, except to this computer. unop never reads HTTP_PROXY or HTTPS_PROXY.",
                                  examples=["http://proxy.example.com:3128"])
    proxy_auth_ref: str | None = Field(None, pattern=r"^(env|file)://.+", description="env://NAME or file:///path with user:password for the proxy, or a complete"
                                       " value such as Bearer TOKEN. It goes to the proxy without TLS.", examples=["env://PROXY_LOGIN"])
    no_proxy: list[str] = Field([], description="Targets without the proxy: a host name, .example.com for all names below it, or a network such as 10.0.0.0/8 for"
                                " addresses.", examples=[[".example.com", "10.0.0.0/8"]])
    approval: str | None = Field(None, description="Approval driver. Default: the terminal.")
    executor: str | None = Field(None, description="Run each workflow in the isolation of this executor plugin.")
    storage: str | None = Field(None, description="Storage plugin for the journal. Default: SQLite in .runtime.")
    retention: Retention = Field(Retention(), description="[retention]: defaults of 'unop journal'.")  # type: ignore[call-arg]
    require_strict_outputs: bool = Field(False, description="Reject runners without strict structured outputs.")
    cli_name: str | None = Field(None, pattern=CLI_NAME, description="The only program name that starts the command line. 'unop alias' makes it."
                                 " A plain file name. This is a check of the name, not an access control. Default: unop.", examples=["ops"])

    plugin_overrides: dict[str, str] = Field({}, description="[plugin_overrides]: if two installed plugins provide the same ID, use this one: ID = its entry point.",
                                             examples=[{"connection:ssh": "my_ssh:CustomSsh"}])

    @field_validator("plugin_overrides")
    @classmethod
    def _overrides(cls, value: dict[str, str]) -> dict[str, str]:
        for name, entry in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*:[A-Za-z0-9][A-Za-z0-9._-]*", name, re.A):
                raise ValueError(f"{name!r} is not the ID of a plugin, such as connection:ssh")
            if not re.fullmatch(r"\w+(\.\w+)*:\w+(\.\w+)*", entry, re.A):
                raise ValueError(f"{entry!r} is not an entry point, such as my_ssh:CustomSsh")
        return value

    @field_validator("proxy_url")
    @classmethod
    def _plain_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if "@" in parts.netloc:
            raise ValueError("write the login of the proxy as proxy_auth_ref, not in the address")
        if parts.scheme != "http" or not parts.hostname or not parts.port or parts.path.strip("/") or parts.query or parts.fragment:
            raise ValueError("write http://host:port. The tunnel to the server has its own TLS")
        return value.rstrip("/")

    @field_validator("no_proxy")
    @classmethod
    def _direct(cls, value: list[str]) -> list[str]:
        for item in value:
            if re.search(r"[/:]|^[\d.]+$", item):
                ipaddress.ip_network(item)
            elif not re.fullmatch(r"\.?[A-Za-z0-9_][A-Za-z0-9_.-]*", item):
                raise ValueError(f"{item} is not a host name, .example.com, or a network")
        return value

    @model_validator(mode="after")
    def _one_proxy(self) -> "Policy":
        if not self.proxy_url and (self.proxy_auth_ref or self.no_proxy):
            raise ValueError("proxy_auth_ref and no_proxy need proxy_url in the same file")
        return self


class Connections(Strict):
    """The connections table."""

    connections: dict[str, Connection | UsedConnection] = {}


MODELS: Mapping[Topic, type[BaseModel]] = {"config": ConfigFile, "connections": Connections, "policy": Policy}


def json_schema(topic: Topic) -> Mapping[str, Json]:
    return MODELS[topic].model_json_schema()


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{key} = {_toml_value(item)}" for key, item in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml_value, value)) + "]"
    return json.dumps(value)


def _options(model: type[BaseModel], skip: tuple[str, ...] = ()) -> list[str]:
    lines = []
    for name, field in model.model_fields.items():
        if name not in skip:
            example = (field.examples or [field.default])[0]
            lines += [f"# {field.description}", f"# {name} = {_toml_value(example)}"]
    return lines


def config_toml(name: str, *, minimal: bool = False) -> str:
    """Return config.toml text. Line 1 is the #:schema header. minimal omits the option comments."""
    header, table = "#:schema ./config.schema.json", ["[workflow]", f"name = {json.dumps(name)}"]
    if minimal:
        return "\n".join([header, *table]) + "\n"
    from .plugins import discover  # plugins.py is not necessary for the models

    top = _options(Config, ("name", "workflow", "connections", "budget", "limits", "custom", "plugins", "subflows", "models", "hooks", "routes"))
    connection = ["# [connections.api]", *_options(Connection)]
    budget = ["# [budget]", *_options(Budget), "", "# [limits]", *_options(Limits)]
    tables = ["# [subflows]", '# notify = "subflows/notify/workflow.py"', "", "# [[hooks]]", '# on = "call.before"',
              '# match = "POST *"', '# command = ["./check.sh"]', "", "# [[routes]]", '# from = "classify"',
              '# field = "severity"', '# equals = "low"', '# to = "end"', "", "# [models]", '# fast = "model-name"']
    other = ["# [custom.example]", "# key = \"value\"", "# Installed plugins: " + (", ".join(discover()) or "none")]
    return "\n".join([header, *top, "", *table, "", *connection, "", *budget, "", *tables, "", *other]) + "\n"
