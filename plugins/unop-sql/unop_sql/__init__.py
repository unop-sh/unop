"""SQL ConnectionDrivers. QUERY runs in a read-only transaction. EXECUTE runs one statement in one transaction."""

import asyncio
import base64
import datetime
import decimal
import json
import math
import os
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from urllib.parse import unquote, urlsplit

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.secrets import Redactor

MAX_ROWS = 1000
WORD = re.compile(r"[A-Za-z]+")
MAX_RESULT = 8 * 1024 * 1024  # characters of JSON
# MySQL permits a comment before the word, and a version number: /*!80000OUTFILE*/. A read-only transaction does not stop it
FILE = re.compile(r"(?<![A-Za-z_])(OUT|DUMP)FILE(?![A-Za-z_])", re.I)
NOT_UNDONE = 1196  # the warning of MySQL for a change in a table without transactions
ARGS = {"QUERY": {"sql", "params"}, "EXECUTE": {"sql", "params", "before", "before_params", "expect_rows"}}


class Failed(Exception):
    """The database refused the statement, and the transaction had no effect."""


class SqlDriver:
    """The path is DATABASE for the text in sql, or DATABASE/NAME for a statement of the operator.

    statements: the table [plugins.<type>.statements], NAME = "SELECT ...". A rule with paths = ["DATABASE/NAME"] permits only this text.
    """

    idempotent = False
    operations = tuple(ARGS)
    scheme = ""
    port = 0
    reads: Collection[str] = ()
    writes: Collection[str] = ()

    def __init__(self, *, statements: Mapping[str, str] = {}, tls: str = "", ca_file: str = "") -> None:
        """tls: verify is the default for a host that is not loopback. off is for a private network only."""
        if tls not in ("", "verify", "off"):
            raise ValueError("tls must be verify or off")
        self._statements, self._tls, self._ca = statements, tls, os.path.expanduser(ca_file)

    def canonicalize(self, raw: Request) -> Request:
        where, op, args = f"{raw.connection}:", raw.op.upper(), dict(raw.args)
        parts = urlsplit(raw.target)
        database, _, name = parts.path.removeprefix("/").partition("/")
        if op not in ARGS:
            raise BlockedRequest(f"{where} the operations are QUERY and EXECUTE")
        if parts.scheme != self.scheme or not parts.hostname or not parts.username or parts.password or not database or parts.query or parts.fragment:
            raise BlockedRequest(f"{where} base_url must be {self.scheme}://USER@HOST without a password, and the path DATABASE or DATABASE/NAME")
        if unknown := args.keys() - ARGS[op]:
            raise BlockedRequest(f"{where} {op} does not take {', '.join(sorted(unknown))}")
        if name:
            if name not in self._statements:
                raise BlockedRequest(f"{where} the operator has no statement {name[:80]!r}")
            if "before" in args or args.get("sql", self._statements[name]) != self._statements[name]:
                raise BlockedRequest(f"{where} the statement {name} is fixed. Give only params")
            args["sql"] = self._statements[name]  # the approval and the journal show the text
        for key in ("sql", "before"):
            if key in args and (not isinstance(args[key], str) or not str(args[key]).strip()):
                raise BlockedRequest(f"{where} {key} must be a text")
        if "sql" not in args:
            raise BlockedRequest(f"{where} give sql, or use the path of a statement")
        for key, words in (("sql", self.reads if op == "QUERY" else self.writes), ("before", self.reads)):
            if key in args and (WORD.match(str(args[key])) or [""])[0].upper() not in words:
                raise BlockedRequest(f"{where} {op} permits {key} that starts with {', '.join(sorted(words))}")
        if self.scheme == "mysql" and any(FILE.search(str(args.get(key, ""))) for key in ("sql", "before")):
            raise BlockedRequest(f"{where} a statement cannot write a file. If OUTFILE or DUMPFILE is a value, put it into params")
        for key in ("params", "before_params"):
            if not isinstance(args.get(key, []), list):
                raise BlockedRequest(f"{where} {key} must be a list")
        if "expect_rows" in args and type(args["expect_rows"]) is not int:
            raise BlockedRequest(f"{where} expect_rows must be a number")
        return raw._replace(op=op, args=args, target=raw.target.rstrip("/"))

    def classify(self, req: Request) -> Risk:
        return "read" if req.op.upper() == "QUERY" else "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        clean = Redactor([secret or ""]).redact
        parts = urlsplit(req.target)
        host = parts.hostname or ""
        verify = self._tls == "verify" or (not self._tls and host not in ("localhost", "127.0.0.1", "::1"))
        try:
            connection = await asyncio.to_thread(self._connect, host, parts.port or self.port, unquote(parts.username or ""), secret or "",
                                                 unquote(parts.path.split("/")[1]), verify, timeout_s)
        except Exception as error:
            raise BlockedRequest(f"{req.connection}: no connection to {host}: {clean(str(error)).strip()[:300]}") from None
        try:
            body = await asyncio.to_thread(self._run, connection, req)
        except Failed as error:
            return Response("", "none", None, clean(str(error))[:2000])
        except Exception as error:  # the connection stopped, thus the result of a commit is not known
            return Response("", "none" if req.op == "QUERY" else "unknown", None, clean(f"{type(error).__name__}: {error}")[:2000])
        finally:
            await asyncio.to_thread(_close, connection)
        return Response("", "applied", None, body)

    def _run(self, connection: Any, req: Request) -> Json:
        args: Any = req.args
        cursor = connection.cursor()
        try:
            self._begin(cursor, req.op == "QUERY")
            before = None
            if "before" in args:
                before = _rows(cursor, args["before"], args.get("before_params", args.get("params", [])))["rows"]
            result = _rows(cursor, args["sql"], args.get("params", []))
            if "expect_rows" in args and result["row_count"] != args["expect_rows"]:
                raise Failed(f"the statement changed {result['row_count']} rows, not {args['expect_rows']}. Nothing changed")
        except Exception as error:
            connection.rollback()  # if this fails, the server rolls back when the connection closes
            if self.scheme == "mysql" and any(row[1] == NOT_UNDONE for row in connection.show_warnings()):
                raise RuntimeError(f"{error}, but a table without transactions keeps its change") from None
            raise error if isinstance(error, Failed) else Failed(f"{type(error).__name__}: {error}") from None
        if req.op == "QUERY":
            connection.rollback()
            return result
        connection.commit()
        return result | ({"before": before} if "before" in args else {})

    def _connect(self, host: str, port: int, user: str, password: str, database: str, verify: bool, timeout_s: float) -> Any:
        raise NotImplementedError

    def _begin(self, cursor: Any, read_only: bool) -> None:
        raise NotImplementedError


class PostgresDriver(SqlDriver):
    scheme, port = "postgres", 5432
    reads = {"SELECT", "WITH", "VALUES", "TABLE", "SHOW", "EXPLAIN"}
    writes = {"INSERT", "UPDATE", "DELETE", "MERGE", "WITH", "SELECT", "CREATE", "ALTER", "DROP", "TRUNCATE", "GRANT", "REVOKE", "COMMENT", "REFRESH"}

    def _connect(self, host: str, port: int, user: str, password: str, database: str, verify: bool, timeout_s: float) -> Any:
        import psycopg

        tls = {"sslmode": "verify-full", "sslrootcert": self._ca or "system"} if verify else {"sslmode": "prefer"}
        # The extended protocol accepts one statement only, thus a text cannot end the read-only transaction.
        connection = psycopg.connect(host=host, port=port, user=user, password=password, dbname=database, connect_timeout=max(1, int(timeout_s)),
                                     options=f"-c statement_timeout={int(timeout_s * 1000)}", autocommit=True, prepare_threshold=0, **tls)  # type: ignore[arg-type]
        return _Manual(connection)

    def _begin(self, cursor: Any, read_only: bool) -> None:
        cursor.execute("BEGIN READ ONLY" if read_only else "BEGIN")


class _Manual:
    """psycopg in autocommit mode, with BEGIN from the driver."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.cursor, self.close = connection.cursor, connection.close

    def commit(self) -> None:
        # COMMIT of a transaction that failed is a ROLLBACK without an error
        if self._connection.execute("COMMIT").statusmessage != "COMMIT":
            raise RuntimeError("the database did not commit")

    def rollback(self) -> None:
        self._connection.execute("ROLLBACK")


class MysqlDriver(SqlDriver):
    scheme, port = "mysql", 3306
    reads = {"SELECT", "WITH", "SHOW", "EXPLAIN", "DESCRIBE"}
    writes = {"INSERT", "UPDATE", "DELETE", "REPLACE", "WITH"}  # MySQL commits DDL immediately: it has no rollback

    def _connect(self, host: str, port: int, user: str, password: str, database: str, verify: bool, timeout_s: float) -> Any:
        import ssl

        import pymysql  # type: ignore[import-untyped]

        tls = ssl.create_default_context(cafile=self._ca or None) if verify else None
        seconds = max(1, int(timeout_s))
        return pymysql.connect(host=host, port=port, user=user, password=password, database=database, ssl=tls, autocommit=False, charset="utf8mb4",
                               connect_timeout=seconds, read_timeout=seconds, write_timeout=seconds, local_infile=False)

    def _begin(self, cursor: Any, read_only: bool) -> None:
        cursor.execute("START TRANSACTION READ ONLY" if read_only else "START TRANSACTION")


def _rows(cursor: Any, sql: str, params: Sequence[Json]) -> dict[str, Json]:
    cursor.execute(sql, list(params) if params else None)
    if cursor.description is None:
        return {"rows": [], "row_count": cursor.rowcount}
    names = [column[0] for column in cursor.description]
    if len(set(names)) != len(names):
        raise Failed("two columns have the same name. Use AS")
    found = cursor.fetchmany(MAX_ROWS + 1)
    if len(found) > MAX_ROWS:
        raise Failed(f"the statement gave more than {MAX_ROWS} rows. Use LIMIT")
    rows: list[Json] = [dict(zip(names, map(_json, row))) for row in found]
    if len(json.dumps(rows)) > MAX_RESULT:
        raise Failed(f"the result has more than {MAX_RESULT} characters. Select less")
    return {"rows": rows, "row_count": len(found)}


def _json(value: Any) -> Json:
    """A decimal and a time are text, so that no digit is lost. NaN and Infinity are text, because JSON does not have them."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode()
    if isinstance(value, (decimal.Decimal, uuid.UUID, datetime.timedelta)):
        return str(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json(item) for item in value]
    return value if value is None or isinstance(value, (bool, int, float, str)) else str(value)


def _close(connection: Any) -> None:
    try:
        connection.close()
    except Exception:  # the server already closed it
        pass
