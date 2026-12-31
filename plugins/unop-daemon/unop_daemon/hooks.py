"""Webhooks: the tables of daemon.toml, and the [webhook] tables of accepted workflow files."""

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from unop import isolate, policy
from unop.contracts import SecretProvider
from unop.defaults.secrets import LocalSecretProvider
from unop.manifest import Manifest, ManifestError, load, webhook
from unop.plugins import start
from unop.runtime import RunError

from .config import Webhook
from .workspace import Workspaces

WINDOW_S = 300
SCAN_S = 2.0  # a client without a signature cannot cause more than one search in this time


class Refuse(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class NotAccepted(Exception):
    """A workflow file declares this webhook, but the operator did not accept this version of the file."""


class Webhooks:
    """Verify HMAC-SHA256(secret, timestamp + "." + body). Accept each signature one time."""

    def __init__(self, hooks: dict[str, Webhook], store: Path, hide: Callable[[str], None]) -> None:
        """hide gets each secret value, so that no answer contains it."""
        self.hooks, self._hide = hooks, hide
        self._store = store
        self._seen: dict[str, float] = {}
        self._oldest = 0
        try:
            self._seen = dict(json.loads(store.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):  # no memory: an older timestamp could be a replay
            self._oldest = int(time.time())
        self._lock = threading.Lock()

    def _secret(self, ref: str) -> str:
        scheme = ref.partition("://")[0]
        provider: SecretProvider = LocalSecretProvider() if scheme in ("env", "file") else start(
            "secret", scheme, policy.load_operator_layers(policy.operator_policy_paths()))
        value = provider.resolve(ref, origin="unop-daemon://webhook")
        if not value:
            raise LookupError(f"{ref} is empty")
        self._hide(value)
        return value

    def known(self) -> list[str]:
        """Read the secrets of this computer, and return a warning for each absent one. A different scheme is not read before a delivery."""
        absent = []
        for name, hook in self.hooks.items():
            if hook.secret_ref.startswith(("env://", "file://")):
                try:
                    self._secret(hook.secret_ref)
                except (LookupError, OSError, ValueError):
                    absent.append(f"webhook {name}: {hook.secret_ref} is not available. Each request gets status 503")
        return absent

    def verify(self, hook: Webhook | None, timestamp: str, signature: str, body: bytes) -> str:
        """Return the path of the workflow. An unknown name and a wrong signature give the same answer."""
        refuse = Refuse(401, "the signature is not valid")
        if hook is None or not re.fullmatch(r"\d{1,12}", timestamp, re.A):
            raise refuse
        try:
            secret = self._secret(hook.secret_ref)
        except Exception as error:  # the sender does not get the name
            print(f"webhook: {hook.secret_ref} is not available: {type(error).__name__}", file=sys.stderr, flush=True)
            raise Refuse(503, "the webhook secret is not available") from error
        expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), signature.encode()):
            raise refuse
        now = time.time()
        if not max(now - WINDOW_S, self._oldest) <= int(timestamp) <= now + WINDOW_S:
            raise Refuse(401, "the timestamp is too old or in the future")
        with self._lock:
            self._seen = {key: expiry for key, expiry in self._seen.items() if expiry > now}
            if expected in self._seen:
                raise Refuse(409, "this delivery was already received")
            self._seen[expected] = int(timestamp) + WINDOW_S + 1
            self._save()
        return hook.path

    def forget(self, signature: str) -> None:
        """The delivery did not start a run. The sender can repeat it."""
        with self._lock:
            self._seen.pop(signature, None)
            self._save()

    def _save(self) -> None:
        """Keep the signatures for the next start. The file has no secret."""
        self._store.parent.mkdir(exist_ok=True)
        temporary = self._store.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._seen), encoding="utf-8")
        os.replace(temporary, self._store)


class Declared:
    """The webhooks that workflow files declare with [webhook] enabled = true. No file is executed."""

    def __init__(self, workspaces: Workspaces, reserved: Mapping[str, set[str]]) -> None:
        """reserved: the secret references that daemon.toml uses in each workspace."""
        self._workspaces, self._reserved = workspaces, reserved
        self._found: list[tuple[str, str]] = []  # workspace, path
        self._at = float("-inf")
        self._lock = threading.Lock()

    def _files(self) -> list[tuple[str, str]]:
        with self._lock:
            if time.monotonic() - self._at > SCAN_S:
                self._found = [(space, path) for space, item in self._workspaces.all.items()
                               for path, manifest in item.manifests().items() if isinstance(manifest, Manifest) and webhook(manifest)]
                self._at = time.monotonic()
            return self._found

    def find(self, space: str, name: str) -> Webhook | None:
        """Read the files again: a file that changed after the acceptance starts nothing."""
        try:
            isolated = isolate.choose(policy.load_operator_layers(policy.operator_policy_paths()), False, None) is not None
        except (policy.PolicyError, RunError) as error:
            raise Refuse(503, "the operator policy is not valid") from error
        waiting, accepted = False, []
        owners: dict[str, set[str]] = {}
        for owner, references in self._reserved.items():
            for ref in references:
                owners.setdefault(ref, set()).add(owner)
        for owner, path in self._files():
            try:
                manifest = load(self._workspaces[owner].root / path)
            except (ManifestError, OSError, ValueError):
                continue
            if (declared := webhook(manifest)) is None:
                continue
            mine = (owner, declared[0]) == (space, name)
            if not policy.is_accepted(policy.Acceptance(manifest.workflow_path, manifest.manifest_digest, manifest.code_digest, isolated)):
                waiting |= mine
                continue
            owners.setdefault(declared[1], set()).add(owner)
            if mine:
                accepted.append(Webhook(path=path, secret_ref=declared[1]))
        if not accepted:
            if waiting:
                raise NotAccepted
            return None
        if len(accepted) > 1:
            raise Refuse(409, "two accepted workflows declare this webhook")
        if len(owners[accepted[0].secret_ref]) > 1:  # a delivery to one could be sent again to the other
            raise Refuse(409, "two workspaces must not use the same secret_ref")
        return accepted[0]
