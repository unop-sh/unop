"""SecretProvider: vault://<mount>/data/<path>#<field> from HashiCorp Vault, KV version 2."""

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Request, Response
from unop.defaults.http import HttpDriver
from unop.defaults.secrets import Redactor

TIMEOUT_S = 10.0
PART = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"  # no '..', no empty part, and nothing that needs percent encoding
REF = re.compile(rf"vault://(?P<path>{PART}(?:/{PART})*/data(?:/{PART})+)#(?P<field>[\w.-]+)", re.A)


class VaultSecrets:
    """secret_ref = "vault://...". VAULT_ADDR and VAULT_TOKEN come from the environment only: a workflow cannot change them."""

    def __init__(self, *, allow_private_network: bool = False, allow_insecure_http: bool = False) -> None:
        """allow_insecure_http: the token goes over http. Use it only in a network that you trust, such as a container network."""
        self._insecure = allow_insecure_http
        self._driver = HttpDriver(allow_private_network=allow_private_network, allow_insecure_http=allow_insecure_http)

    def resolve(self, ref: str, *, origin: str) -> str:
        """Return the newest version of the field. The kernel checks that the operator bound ref to origin."""
        found = REF.fullmatch(ref)
        if not found:
            raise LookupError("a Vault reference must be vault://<mount>/data/<path>#<field>")
        address, token = os.environ.get("VAULT_ADDR", "").rstrip("/"), os.environ.get("VAULT_TOKEN", "")
        if not address or not token:
            raise LookupError("VAULT_ADDR and VAULT_TOKEN must be set")
        if not re.fullmatch(r"[\x21-\x7e]+", token):  # http.client puts a bad header value in its error message
            raise LookupError("VAULT_TOKEN has a space, a line break, or a character that is not ASCII")
        redact = Redactor([token]).redact
        try:
            url = urlsplit(address)
            url.port
        except ValueError:
            raise LookupError("VAULT_ADDR is not a valid address") from None
        if url.query or url.fragment:
            raise LookupError("VAULT_ADDR must have no query and no fragment")
        if url.scheme != "https" and not (url.scheme == "http" and (self._insecure or url.hostname in ("127.0.0.1", "localhost", "::1"))):
            raise LookupError("VAULT_ADDR must be an https address, or http on this computer. For your own network, the operator can set"
                              " allow_insecure_http = true in [plugins.vault] of policy.toml")
        request = Request("vault", "GET", f"{address}/v1/{found['path']}", {})
        try:
            reply = self._send(self._driver.canonicalize(request), token)
        except BlockedRequest as error:
            raise LookupError(f"{redact(str(error))}. For your own network, the operator can set allow_private_network = true"
                              " in [plugins.vault] of policy.toml") from None
        if reply.effect != "applied":  # the body can have data of the server: give the status only
            problem = f"status {reply.status}" if reply.status else redact(str(reply.body))
            raise LookupError(f"Vault did not give {ref}: {problem}")
        value = reply.body
        for key in ("data", "data", found["field"]):
            value = value.get(key) if isinstance(value, dict) else None
        if not isinstance(value, str) or not value:
            raise LookupError(f"Vault has no text for {ref}")
        return value

    def _send(self, request: Request, token: str) -> Response:
        """resolve() is not async, and the kernel calls it in its event loop. Thus the request has a loop of its own."""
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(lambda: asyncio.run(self._driver.send(request, f"Bearer {token}", "", TIMEOUT_S))).result()
