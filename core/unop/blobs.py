"""Large payloads outside the database, and the codecs for them and for the archives.

A blob is .runtime/blobs/<SHA-256 of its text>. Its first line is the name of the codec, and the rest is the compressed text.
The column has a reference. It is JSON with a space at the start: the journal writes no other value with that space.
"""

import gzip
import hashlib
import json
import lzma
import os
import secrets
import sqlite3
from collections.abc import Callable, Iterator, Set
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Literal, NamedTuple, cast

from . import plugins, policy
from .contracts import Compressor

MIN_BYTES = 64 * 1024  # a payload above this size is a blob
PREFIX = ' {"blob": "'


class BlobError(sqlite3.DatabaseError):
    """A blob is absent or damaged. A caller that expects a damaged journal also expects this."""


class _Codec(NamedTuple):
    suffix: str
    open: Callable[[BinaryIO, Literal["rb", "wb"]], BinaryIO]


BUILT_IN = {"none": _Codec("", lambda file, mode: file),
            "gzip": _Codec(".gz", lambda file, mode: cast(BinaryIO, gzip.GzipFile(fileobj=file, mode=mode, mtime=0, filename=""))),
            "xz": _Codec(".xz", lambda file, mode: cast(BinaryIO, lzma.LZMAFile(file, mode)))}


def codec(name: str) -> Compressor:
    """A codec of the standard library, or the plugin compress:<name>."""
    if name in BUILT_IN:
        return cast(Compressor, BUILT_IN[name])
    driver: Compressor = plugins.start("compress", name, policy.load_operator_layers(policy.operator_policy_paths()))
    return driver


@contextmanager
def stream(codec: Compressor, file: BinaryIO, mode: Literal["rb", "wb"]) -> Iterator[BinaryIO]:
    opened = codec.open(file, mode)
    try:
        yield opened
    finally:
        if opened is not file:
            opened.close()


def sync(directory: Path) -> None:
    """Make the new name of a file permanent. Windows has no such operation."""
    if os.name == "posix":
        handle = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


class Blobs:
    def __init__(self, directory: Path, compression: str = "gzip") -> None:
        self._directory, self._compression = directory, compression

    def pack(self, text: str) -> str:
        """Return the text, or a reference to its blob. The same text has one blob."""
        data = text.encode()
        if len(data) <= MIN_BYTES:
            return text
        name = hashlib.sha256(data).hexdigest()
        path = self._directory / name
        if not path.exists():
            self._directory.mkdir(mode=0o700, exist_ok=True)
            part = self._directory / f"{secrets.token_hex(8)}.part"
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(f"{self._compression}\n".encode())
                with stream(codec(self._compression), file, "wb") as out:
                    out.write(data)
                file.flush()
                os.fsync(file.fileno())
            part.replace(path)
            sync(self._directory)
        return f'{PREFIX}{name}", "bytes": {len(data)}}}'

    def unpack(self, text: str) -> str:
        """Return the text, or the text of the blob that it names. Check the SHA-256."""
        if not text.startswith(PREFIX):
            return text
        reference = json.loads(text)
        name, size = str(reference["blob"]), int(reference["bytes"])
        try:
            with open(self._directory / name, "rb") as file, stream(codec(file.readline(100).decode().rstrip("\n")), file, "rb") as source:
                data = bytearray()
                while len(data) <= size and (part := source.read(size + 1 - len(data))):  # one read can give less than its size
                    data += part
        except Exception as error:  # each codec has its own errors
            raise BlobError(f"cannot read the blob {name}: {error}") from error
        if hashlib.sha256(data).hexdigest() != name:
            raise BlobError(f"the blob {name} was changed")
        return data.decode()

    def size(self, text: str | None = None) -> int:
        """The bytes on disk of the blob that a reference names. Without a reference: of all blobs."""
        if text is not None:
            path = self._directory / json.loads(text)["blob"]
            return path.stat().st_size if path.exists() else 0
        return sum(path.stat().st_size for path in self._directory.glob("*"))

    def keep(self, references: Set[str]) -> None:
        """Delete each other blob, and the rest of a write that did not end. The caller holds the lock of the writers."""
        names = {json.loads(text)["blob"] for text in references}
        for path in self._directory.glob("*"):
            if path.name not in names:
                path.unlink(missing_ok=True)
