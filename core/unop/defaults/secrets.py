"""env://, file://, and oauth:// SecretProvider, and the redactor."""

import base64
import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

MARK = "[REDACTED]"
SCHEMES = ("env", "file", "oauth")


class LocalSecretProvider:
    def resolve(self, ref: str, *, origin: str) -> str:
        """Return the secret. The kernel checks that the operator bound ref to origin."""
        scheme, _, name = ref.partition("://")
        if scheme == "env" and os.environ.get(name):
            return os.environ[name]
        if scheme == "file" and Path(name).is_file():
            return Path(name).read_text(encoding="utf-8").rstrip("\r\n")
        if scheme == "oauth":
            from . import oauth

            return oauth.resolve(name, origin=origin)
        raise LookupError(f"secret {ref} is not available")


def _forms(secret: str) -> set[str]:
    encoded = {quote(secret), quote(secret, safe=""), quote_plus(secret)}
    encoded |= {re.sub(r"%[0-9A-F]{2}", lambda match: match[0].lower(), form) for form in encoded}
    encoded.add(json.dumps(secret)[1:-1])
    for offset in range(3):  # in a longer Base64 text, the secret starts at one of three bit offsets
        text = base64.b64encode(b"\0" * offset + secret.encode()).decode().rstrip("=")
        inner = text[-(-offset * 8 // 6):-1]  # the last character can also hold bits of the text that follows
        if len(inner) >= 4:  # a shorter form would remove ordinary text
            encoded |= {inner, inner.replace("+", "-").replace("/", "_")}
    return encoded | {secret}


def _parts(secret: str) -> list[str]:
    """The token of "Bearer <token>", and the pair and the password of "Basic <base64>". A server can send each one back alone."""
    scheme, _, token = secret.partition(" ")
    if scheme.lower() != "basic":
        return [token]
    token = token.strip()
    try:
        pair = base64.b64decode(token + "==").decode(errors="replace")
    except ValueError:
        return [token]
    user, colon, password = pair.partition(":")
    if not colon:
        return [token]
    key = password if len(password) >= 4 else user  # "<key>:" and "<key>:X" are usual for an API key
    return [token, pair if user or password else "", key if len(key) >= 4 else ""]  # a shorter text would remove ordinary text


class Redactor:
    """Replace the raw, URL-encoded, and Base64 forms of each secret, and of the parts of an Authorization value."""

    def __init__(self, secrets: Iterable[str]) -> None:
        parts = {part for secret in secrets for part in (secret, *_parts(secret), *(line for line in secret.splitlines() if len(line) >= 16))}
        forms = {form for part in parts if part for form in _forms(part)}  # also each line of a private key
        self._pattern = re.compile("|".join(map(re.escape, sorted(forms, key=len, reverse=True)))) if forms else None

    def redact(self, text: str) -> str:
        return self._pattern.sub(MARK, text) if self._pattern else text

    def clean(self, value: Any) -> Any:
        """Redact each text in a JSON value."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return {self.redact(key): self.clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.clean(item) for item in value]
        return value
