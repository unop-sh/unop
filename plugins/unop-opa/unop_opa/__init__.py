"""Ask an Open Policy Agent server about each approval. The policy answers allow, deny, or ask."""

import asyncio
import http.client
import ipaddress
import json
import os
import re
import sys
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from unop.contracts import Action
from unop.defaults.approval import CliApprovalDriver
from unop.defaults.secrets import Redactor

ANSWERS = {"allow": True, "deny": False, "ask": None, True: True, False: False}
MAX_BYTES = 1024 * 1024


class OpaDriver:
    """url: the rule, for example http://127.0.0.1:8181/v1/data/unop/decision. token_env: the variable that contains the token."""

    def __init__(self, *, url: str = "", token_env: str = "", timeout_s: float = 10, allow_insecure_http: bool = False) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or not parts.path.startswith("/v1/data/"):
            raise ValueError("url must be the address of a rule: https://HOST/v1/data/PACKAGE/RULE")
        if parts.scheme == "http" and not allow_insecure_http and not _loopback(parts.hostname):
            raise ValueError("use https or a loopback address. For your own network, set allow_insecure_http = true")
        self._url, self._timeout_s = parts, timeout_s
        self._token = os.environ.get(token_env, "") if token_env else ""
        if token_env and not self._token:
            raise ValueError(f"the environment variable {token_env} is not set")

    async def ask(self, action: Action) -> bool | None:
        try:
            answer = await asyncio.to_thread(self.query, action._asdict() | {"request": action.request._asdict()})
        except (OSError, ValueError, http.client.HTTPException) as error:  # a person decides
            print(f"OPA gave no answer: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            return await CliApprovalDriver().ask(action)
        print(f"OPA: {({True: 'allow', False: 'deny', None: 'ask'})[answer]}", file=sys.stderr, flush=True)
        return await CliApprovalDriver().ask(action) if answer is None else answer

    def query(self, data: Mapping[str, Any]) -> bool | None:
        """An undefined rule is None: OPA has no opinion. Another value than allow, deny, ask, or a Boolean is an error."""
        connect = http.client.HTTPSConnection if self._url.scheme == "https" else http.client.HTTPConnection
        connection = connect(self._url.hostname or "", self._url.port, timeout=self._timeout_s)
        headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {self._token}"} if self._token else {})
        try:
            connection.request("POST", self._url.path, json.dumps({"input": data}).encode(), headers)
            response = connection.getresponse()
            text = response.read(MAX_BYTES).decode(errors="replace")
        finally:
            connection.close()
        if response.status != 200:
            raise ValueError(f"status {response.status}: {Redactor([self._token]).redact(text)[:300]}")
        reply = json.loads(text)
        if "result" not in reply:
            return None
        result = reply["result"]
        if not isinstance(result, (str, bool)) or result not in ANSWERS:
            raise ValueError(f"the rule gave {str(result)[:100]!r}, not allow, deny, or ask")
        return ANSWERS[result]


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def main() -> int:
    """A hook: python -m unop_opa. The input of the rule is the JSON object of the hook. Only deny refuses."""
    from unop import policy

    table = policy.plugin_table(policy.load_operator_layers(policy.operator_policy_paths()), "opa")
    try:
        answer = OpaDriver(**table).query(json.load(sys.stdin))
    except (OSError, ValueError, TypeError, http.client.HTTPException) as error:
        print(re.sub(r"\s+", " ", f"OPA gave no answer: {type(error).__name__}: {error}"), file=sys.stderr)
        return 1  # unop refuses the call, because the hook failed
    if answer is False:
        print("OPA: deny", file=sys.stderr)
        return 2
    return 0
