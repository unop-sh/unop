"""connection:vector: search by meaning, with rules for each collection. The path is collection/NAME, thus the policy decides who reads and writes what.

base_url = "sqlite://local" keeps one SQLite file. base_url = "postgres://USER@HOST" uses PostgreSQL with pgvector, and needs psycopg.
"""

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import time
from collections.abc import Iterator, Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.secrets import Redactor
from unop.policy import split

MAX_ITEMS = 1000
MAX_DIMENSIONS = 16_000  # the limit of pgvector
MAX_TEXT = 100_000
MAX_METADATA = 16 * 1024
MAX_LIMIT = 100
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")  # no upper case: two names that look equal are equal
PATTERN = re.compile(r"[a-z0-9_*-]{1,63}")  # a rule that permits "public_*" also permits each name that this pattern finds
ARGS = {"SEARCH": {"vector", "limit", "filter", "min_score", "model"}, "LIST_COLLECTIONS": set[str](), "UPSERT": {"items", "vectors", "model"}, "DELETE": {"ids"}}
TABLES = ("CREATE TABLE IF NOT EXISTS unop_collections (name text PRIMARY KEY, dimensions integer NOT NULL, model text, revision integer NOT NULL)",
          "CREATE TABLE IF NOT EXISTS unop_items (collection text NOT NULL, id text NOT NULL, vector {vector} NOT NULL, content text, metadata {json} NOT NULL,"
          " sha256 text NOT NULL, revision integer NOT NULL, written_at {real} NOT NULL, written_by text NOT NULL, PRIMARY KEY (collection, id))")


class Refused(Exception):
    """The store did not accept the request, and nothing changed."""


class VectorDriver:
    """The table [plugins.vector]. path: the SQLite file, from the directory of the command. database and tls: for PostgreSQL."""

    idempotent = False  # the answer of UPSERT has the earlier items, and a second UPSERT would give the new ones
    operations = tuple(ARGS)

    def __init__(self, *, path: str = ".runtime/vectors.db", database: str = "postgres", tls: str = "", ca_file: str = "") -> None:
        if tls not in ("", "verify", "off"):
            raise ValueError("tls must be verify or off")
        self._path, self._database, self._tls, self._ca = Path(path).expanduser(), database, tls, os.path.expanduser(ca_file)

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict(raw.args)
        if op not in ARGS:
            raise BlockedRequest(f"{where} the operations are {', '.join(ARGS)}")
        if unknown := args.keys() - ARGS[op]:
            raise BlockedRequest(f"{where} {op} does not take {', '.join(sorted(unknown))}")
        try:
            base, path = split(raw.target)
        except ValueError as error:
            raise BlockedRequest(f"{where} {error}") from None
        parts = urlsplit(base)
        if base != "sqlite://local" and not (parts.scheme == "postgres" and parts.username):
            raise BlockedRequest(f"{where} base_url must be sqlite://local or postgres://USER@HOST")
        kind, _, name = path.partition("/")
        if kind != "collection" or not (PATTERN if op == "LIST_COLLECTIONS" else NAME).fullmatch(name):
            raise BlockedRequest(f"{where} the path is collection/NAME. A name has a-z, 0-9, _ and -" + (", and here also *" if op == "LIST_COLLECTIONS" else ""))
        if not isinstance(args.get("model", ""), str):
            raise BlockedRequest(f"{where} model must be a text")
        problem = {"SEARCH": _search_problem, "UPSERT": _upsert_problem, "DELETE": _delete_problem}.get(op, lambda _: None)(args)
        if problem:
            raise BlockedRequest(f"{where} {problem}")
        if op == "UPSERT":  # a person reads the approval from the left: first the texts, then the numbers
            args = {name: args[name] for name in ("model", "items", "vectors") if name in args}
        return raw._replace(op=op, args=args)

    def classify(self, req: Request) -> Risk:
        return "mutate" if req.op.upper() in ("UPSERT", "DELETE") else "read"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        clean = Redactor([secret or ""]).redact
        base, path = split(req.target)
        name = path.partition("/")[2]
        args: Any = req.args
        try:
            store: Store = await asyncio.to_thread(self._postgres, urlsplit(base), secret or "", timeout_s) if base.startswith("postgres") else Sqlite(self._path, self.classify(req) == "mutate", timeout_s)
        except Exception as error:
            raise BlockedRequest(f"{req.connection}: no connection to the store: {clean(str(error)).strip()[:300]}") from None
        work = {"SEARCH": lambda: store.search(name, args), "LIST_COLLECTIONS": lambda: store.collections(name),
                "UPSERT": lambda: store.upsert(name, args, external_key), "DELETE": lambda: store.delete(name, args["ids"])}[req.op]
        try:
            return Response("", "applied", None, await asyncio.to_thread(work))
        except Refused as error:
            return Response("", "none", None, clean(str(error))[:2000])
        except Exception as error:  # the connection stopped, thus the result of a commit is not known
            return Response("", "unknown" if self.classify(req) == "mutate" else "none", None, clean(f"{type(error).__name__}: {error}")[:2000])
        finally:
            await asyncio.to_thread(store.close)

    def _postgres(self, parts: Any, password: str, timeout_s: float) -> "Store":
        try:
            import psycopg
        except ImportError:
            raise RuntimeError("PostgreSQL needs psycopg: install unop-vector[pgvector]") from None
        verify = self._tls == "verify" or (not self._tls and parts.hostname not in ("localhost", "127.0.0.1"))
        tls: Any = {"sslmode": "verify-full", "sslrootcert": self._ca or "system"} if verify else {"sslmode": "prefer"}
        return Postgres(psycopg.connect(host=parts.hostname, port=parts.port or 5432, user=unquote(parts.username), password=password, dbname=self._database, autocommit=True,
                                        connect_timeout=max(1, int(timeout_s)), options=f"-c statement_timeout={int(timeout_s * 1000)}", **tls))


def numbers(vector: Any) -> list[float]:
    """A list of numbers, or the base64 text of little-endian float32 values, as an embeddings endpoint gives with encoding_format = "base64"."""
    if isinstance(vector, str):
        try:
            data = base64.b64decode(vector, validate=True)
            vector = list(struct.unpack(f"<{len(data) // 4}f", data))
        except (binascii.Error, struct.error, ValueError):
            raise ValueError("a vector is not valid base64 of float32 values") from None
    if not isinstance(vector, list) or not 1 <= len(vector) <= MAX_DIMENSIONS:
        raise ValueError(f"a vector has 1 to {MAX_DIMENSIONS} numbers")
    if not all(type(value) in (int, float) and math.isfinite(value) for value in vector):
        raise ValueError("a vector has a value that is not a number")
    found = [float(value) for value in vector]
    if not 0 < math.sumprod(found, found) < math.inf:
        raise ValueError("a vector must not be zero, or too large")
    return found


def _problem(vector: Any) -> str | None:
    try:
        numbers(vector)
    except (ValueError, OverflowError) as error:
        return str(error)
    return None


def _search_problem(args: Mapping[str, Any]) -> str | None:
    if problem := _problem(args.get("vector")):
        return problem
    if type(args.get("limit", 1)) is not int or not 1 <= args.get("limit", 1) <= MAX_LIMIT:
        return f"limit must be 1 to {MAX_LIMIT}"
    if type(args.get("min_score", 0)) not in (int, float) or not -1 <= args.get("min_score", 0) <= 1:
        return "min_score must be -1 to 1"
    where = args.get("filter", {})
    if not isinstance(where, dict) or not all(value is None or isinstance(value, (str, int, float, bool)) for value in where.values()):
        return "filter must be an object with one text, number, or true or false for each metadata key"
    return None


def _id(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[^\x00-\x1f\x7f]{1,200}", value))


def _upsert_problem(args: Mapping[str, Any]) -> str | None:
    items, vectors = args.get("items"), args.get("vectors")
    if not isinstance(items, list) or not isinstance(vectors, list) or not 1 <= len(items) <= MAX_ITEMS or len(items) != len(vectors):
        return f"items and vectors must be two lists with 1 to {MAX_ITEMS} entries each, in the same order"
    for item in items:
        if not isinstance(item, dict) or item.keys() - {"id", "text", "metadata"} or not _id(item.get("id")):
            return "an item has id, and can have text and metadata. An id has 1 to 200 characters without a control character"
        if not isinstance(item.get("text", ""), str) or len(item.get("text", "")) > MAX_TEXT or "\0" in item.get("text", ""):
            return f"the text of an item has at most {MAX_TEXT} characters, and none of them is NUL"
        if not isinstance(item.get("metadata", {}), dict) or len(kept := json.dumps(item.get("metadata", {}))) > MAX_METADATA or "\\u0000" in kept:
            return f"the metadata of an item must be an object with at most {MAX_METADATA} characters of JSON"
    if len({item["id"] for item in items}) < len(items):
        return "two items have the same id"
    return next(filter(None, map(_problem, vectors)), None) or (None if len({len(numbers(vector)) for vector in vectors}) == 1 else "the vectors have different lengths")


def _delete_problem(args: Mapping[str, Any]) -> str | None:
    ids = args.get("ids")
    return None if isinstance(ids, list) and 1 <= len(ids) <= MAX_ITEMS and all(map(_id, ids)) else f"ids must be a list with 1 to {MAX_ITEMS} ids"


class Store:
    """The rules of both stores. A write is one transaction, and it holds the row of its collection."""

    mark, lock = "?", ""

    def execute(self, sql: str, values: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        raise NotImplementedError

    def transaction(self, write: bool) -> contextlib.AbstractContextManager[None]:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def create(self) -> None:
        raise NotImplementedError

    def ready(self) -> bool:
        """False: nobody wrote an item yet."""
        raise NotImplementedError

    def pack(self, vector: Sequence[float]) -> Any:
        raise NotImplementedError

    def unpack(self, value: Any) -> list[float]:
        raise NotImplementedError

    def nearest(self, name: str, vector: Sequence[float], where: Mapping[str, Any], least: float, limit: int) -> tuple[int, list[tuple[Any, ...]]]:
        """The number of compared items, and rows of (score, id, content, metadata, sha256, revision, written_at, written_by)."""
        raise NotImplementedError

    def collection(self, name: str, lock: str = "") -> dict[str, Any] | None:
        rows = self.execute(f"SELECT dimensions, model, revision FROM unop_collections WHERE name = {self.mark}{lock}", [name])
        return dict(zip(("dimensions", "model", "revision"), rows[0])) if rows else None

    def collections(self, pattern: str) -> Json:
        if not self.ready():
            return {"collections": []}
        rows = self.execute("SELECT c.name, c.dimensions, c.model, c.revision, count(i.id) FROM unop_collections c LEFT JOIN unop_items i ON i.collection = c.name"
                            " GROUP BY c.name, c.dimensions, c.model, c.revision ORDER BY c.name")
        return {"collections": [dict(zip(("name", "dimensions", "model", "revision", "items"), row)) for row in rows if fnmatchcase(row[0], pattern)]}

    def search(self, name: str, args: Mapping[str, Any]) -> Json:
        """The matches with their origin: which text, which version of it, and which call of unop wrote it. The journal keeps this answer."""
        vector = numbers(args["vector"])
        if not self.ready():
            raise Refused(f"there is no collection {name}")
        with self.transaction(False):
            found = self._same(name, self.collection(name), len(vector), args.get("model"))
            count, rows = self.nearest(name, vector, args.get("filter", {}), args.get("min_score", -1), args.get("limit", 10))
        keys = ("score", "id", "text", "metadata", "sha256", "revision", "written_at", "written_by")
        matches: list[Json] = [dict(zip(keys, (round(row[0], 6), *row[1:]))) for row in rows]
        digest = hashlib.sha256(struct.pack(f"<{len(vector)}d", *vector)).hexdigest()
        return {"collection": name, "metric": "cosine", **found, "compared": count, "query_sha256": digest, "matches": matches}

    @staticmethod
    def _same(name: str, found: dict[str, Any] | None, dimensions: int, model: Any) -> dict[str, Any]:
        """Vectors of two models are not comparable, also if they have the same length."""
        if found is None:
            raise Refused(f"there is no collection {name}")
        if found["dimensions"] != dimensions:
            raise Refused(f"the collection {name} has {found['dimensions']} dimensions, and the vector has {dimensions}")
        if model and found["model"] and found["model"] != model:
            raise Refused(f"the collection {name} has vectors of the model {found['model']}, not of {model}")
        return found

    def _items(self, name: str, ids: Sequence[str]) -> list[dict[str, Json]]:
        found: list[dict[str, Json]] = []
        for id in ids:
            for vector, content, metadata in self.execute(f"SELECT vector, content, metadata FROM unop_items WHERE collection = {self.mark} AND id = {self.mark}", [name, id]):
                numbers_: list[Json] = [*self.unpack(vector)]
                found.append({"item": {"id": id, "metadata": _object(metadata)} | ({} if content is None else {"text": content}), "vector": numbers_})
        return found

    def upsert(self, name: str, args: Mapping[str, Any], key: str) -> Json:
        vectors, model = [numbers(vector) for vector in args["vectors"]], args.get("model")
        self.create()
        with self.transaction(True):
            self.execute(f"INSERT INTO unop_collections (name, dimensions, model, revision) VALUES ({', '.join([self.mark] * 4)}) ON CONFLICT (name) DO NOTHING", [name, len(vectors[0]), model, 0])
            found = self._same(name, self.collection(name, self.lock), len(vectors[0]), model)
            before = self._items(name, [item["id"] for item in args["items"]])
            revision, now = found["revision"] + 1, time.time()
            for item, vector in zip(args["items"], vectors):
                self.execute(f"DELETE FROM unop_items WHERE collection = {self.mark} AND id = {self.mark}", [name, item["id"]])
                self.execute(f"INSERT INTO unop_items VALUES ({', '.join([self.mark] * 9)})",
                             [name, item["id"], self.pack(vector), item.get("text"), json.dumps(item.get("metadata", {}), ensure_ascii=False),
                              hashlib.sha256(item.get("text", "").encode()).hexdigest(), revision, now, key])
            self.execute(f"UPDATE unop_collections SET revision = {self.mark} WHERE name = {self.mark}", [revision, name])
        old = {row["item"]["id"] for row in before}  # type: ignore[index, call-overload]
        return {"collection": name, "revision": revision, "count": len(vectors), "undo": _undo([item["id"] for item in args["items"] if item["id"] not in old], before, found["model"])}

    def delete(self, name: str, ids: Sequence[str]) -> Json:
        if not self.ready():
            raise Refused(f"there is no collection {name}")
        with self.transaction(True):
            found = self.collection(name, self.lock)
            if found is None:
                raise Refused(f"there is no collection {name}")
            before = self._items(name, list(dict.fromkeys(ids)))
            for row in before:
                self.execute(f"DELETE FROM unop_items WHERE collection = {self.mark} AND id = {self.mark}", [name, row["item"]["id"]])  # type: ignore[index, call-overload]
            self.execute(f"UPDATE unop_collections SET revision = revision + 1 WHERE name = {self.mark}", [name])
            # An empty collection has no dimensions and no model to keep.
            self.execute(f"DELETE FROM unop_collections WHERE name = {self.mark} AND NOT EXISTS (SELECT 1 FROM unop_items WHERE collection = {self.mark})", [name, name])
        return {"collection": name, "count": len(before), "undo": _undo([], before, found["model"])}


def _undo(added: Sequence[str], before: Sequence[Mapping[str, Json]], model: Any) -> Json:
    """delete: the arguments of a DELETE. upsert: the arguments of an UPSERT. None: this part is not necessary."""
    ids: list[Json] = [*added]
    old: dict[str, Json] = {"items": [row["item"] for row in before], "vectors": [row["vector"] for row in before]} | ({"model": model} if model else {})
    return {"delete": {"ids": ids} if ids else None, "upsert": old if before else None}


def _object(value: Any) -> Json:
    found: Json = json.loads(value) if isinstance(value, str) else value
    return found


def _fits(metadata: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    return all(key in metadata and metadata[key] == value and isinstance(metadata[key], bool) == isinstance(value, bool) for key, value in where.items())


def _refused(error: Exception) -> Refused:
    """The transaction had an error before its COMMIT, thus nothing changed."""
    return error if isinstance(error, Refused) else Refused(f"{type(error).__name__}: {error}")


class Sqlite(Store):
    """shortcut: a search compares each vector of the collection. Use PostgreSQL with an index above about 50,000 vectors."""

    def __init__(self, path: Path, write: bool, timeout_s: float) -> None:
        self._db: sqlite3.Connection | None = None
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        if write or path.exists():  # a read does not make a file
            self._db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=timeout_s, isolation_level=None, check_same_thread=False)

    def execute(self, sql: str, values: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        assert self._db
        return self._db.execute(sql, values).fetchall()

    @contextlib.contextmanager
    def transaction(self, write: bool) -> Iterator[None]:
        self.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
        except Exception as error:
            self.execute("ROLLBACK")
            raise _refused(error) from error
        self.execute("COMMIT")

    def close(self) -> None:
        if self._db:
            self._db.close()

    def create(self) -> None:
        for table in TABLES:
            self.execute(table.format(vector="blob", json="text", real="real"))

    def ready(self) -> bool:
        return self._db is not None and bool(self.execute("SELECT 1 FROM sqlite_master WHERE name = 'unop_items'"))

    def pack(self, vector: Sequence[float]) -> bytes:
        return struct.pack(f"<{len(vector)}d", *vector)

    def unpack(self, value: bytes) -> list[float]:
        return [*struct.unpack(f"<{len(value) // 8}d", value)]

    def nearest(self, name: str, vector: Sequence[float], where: Mapping[str, Any], least: float, limit: int) -> tuple[int, list[tuple[Any, ...]]]:
        assert self._db
        size, count = math.hypot(*vector), 0
        scores: list[tuple[float, str]] = []
        for id, value, metadata in self._db.execute("SELECT id, vector, metadata FROM unop_items WHERE collection = ?", [name]):
            if where and not _fits(json.loads(metadata), where):
                continue
            count += 1
            other = self.unpack(value)
            score = math.sumprod(vector, other) / size / math.sqrt(math.sumprod(other, other))
            if score >= least:
                scores.append((-score, id))
        rows = []
        for score, id in sorted(scores)[:limit]:  # the same score: in the order of the ids, thus a search is repeatable
            [(content, metadata, *rest)] = self.execute("SELECT content, metadata, sha256, revision, written_at, written_by FROM unop_items WHERE collection = ? AND id = ?", [name, id])
            rows.append((-score, id, content, _object(metadata), *rest))
        return count, rows


class Postgres(Store):
    """pgvector. An administrator does CREATE EXTENSION vector one time. The vectors are float32."""

    mark, lock = "%s", " FOR UPDATE"

    def __init__(self, connection: Any) -> None:
        self._db = connection

    def execute(self, sql: str, values: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        cursor = self._db.execute(sql, values)
        return list(cursor.fetchall()) if cursor.description else []

    @contextlib.contextmanager
    def transaction(self, write: bool) -> Iterator[None]:
        self.execute("BEGIN" if write else "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            yield
        except Exception as error:
            with contextlib.suppress(Exception):  # the server rolls back when the connection closes
                self.execute("ROLLBACK")
            raise _refused(error) from error
        if self._db.execute("COMMIT").statusmessage != "COMMIT":  # COMMIT of a transaction that failed is a ROLLBACK without an error
            raise Refused("the database did not commit")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._db.close()

    def create(self) -> None:
        if self.ready():
            return
        with self.transaction(True):
            self.execute("SELECT pg_advisory_xact_lock(7205759)")  # two first writes at the same time
            for table in TABLES:
                self.execute(table.format(vector="vector", json="jsonb", real="double precision"))

    def ready(self) -> bool:
        return self.execute("SELECT to_regclass('unop_items')")[0][0] is not None

    def pack(self, vector: Sequence[float]) -> str:
        return json.dumps([*vector])

    def unpack(self, value: str) -> list[float]:
        return [float(number) for number in json.loads(value)]

    def nearest(self, name: str, vector: Sequence[float], where: Mapping[str, Any], least: float, limit: int) -> tuple[int, list[tuple[Any, ...]]]:
        given = [self.pack(vector), name, json.dumps(where)]
        [(count,)] = self.execute("SELECT count(*) FROM unop_items WHERE collection = %s AND metadata @> %s::jsonb", given[1:])
        rows = self.execute("SELECT * FROM (SELECT 1 - (vector <=> %s::vector) AS score, id, content, metadata, sha256, revision, written_at, written_by FROM unop_items"
                            " WHERE collection = %s AND metadata @> %s::jsonb) found WHERE score >= %s ORDER BY score DESC, id LIMIT %s", [*given, least, limit])
        return count, rows
