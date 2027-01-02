"""The tests with a server need UNOP_TEST_POSTGRES or UNOP_TEST_MYSQL: HOST:PORT. The user is root, the password is test, the database is ops."""

import asyncio
import os
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop_sql import MAX_RESULT, Failed, MysqlDriver, PostgresDriver, SqlDriver, _rows

DRIVERS = {"postgres": PostgresDriver, "mysql": MysqlDriver}
FIXED = {"close": "UPDATE tickets SET state = 'closed' WHERE id = %s", "all": "SELECT id FROM tickets ORDER BY id"}


@pytest.fixture(params=["postgres", "mysql"])
def server(request: Any) -> tuple[SqlDriver, str]:
    address = os.environ.get(f"UNOP_TEST_{request.param.upper()}")
    if not address:
        pytest.skip(f"no {request.param} server")
    driver, url = DRIVERS[request.param](statements=FIXED), f"{request.param}://root@{address}"
    if request.param == "postgres":
        send(driver, url, "EXECUTE", sql="DROP TABLE IF EXISTS tickets")
        send(driver, url, "EXECUTE", sql="CREATE TABLE tickets (id int PRIMARY KEY, state text NOT NULL, cost numeric(20, 2), at timestamp)")
    else:
        import pymysql
        host, _, port = address.partition(":")
        with pymysql.connect(host=host, port=int(port), user="root", password="test", database="ops", autocommit=True) as connection:
            cursor = connection.cursor()
            cursor.execute("DROP TABLE IF EXISTS tickets")
            cursor.execute("CREATE TABLE tickets (id int PRIMARY KEY, state varchar(20) NOT NULL, cost decimal(20, 2), at datetime) ENGINE=InnoDB")
    send(driver, url, "EXECUTE", sql="INSERT INTO tickets VALUES (1, 'open', 12345678901234567.89, '2026-01-02 03:04:05'), (2, 'open', NULL, NULL)")
    return driver, url


def send(driver: SqlDriver, url: str, op: str, path: str = "ops", secret: str = "test", timeout: float = 10, **args: Any) -> Response:
    request = driver.canonicalize(Request("db", op, f"{url}/{path}", args))
    return asyncio.run(driver.send(request, secret, "key", timeout))


def states(server: Any) -> list[str]:
    driver, url = server
    return [row["state"] for row in send(driver, url, "QUERY", sql="SELECT state FROM tickets ORDER BY id").body["rows"]]  # type: ignore[index, call-overload]


def test_query(server: Any) -> None:
    driver, url = server
    reply = send(driver, url, "QUERY", sql="SELECT * FROM tickets WHERE id = %s", params=[1])
    assert reply.effect == "applied" and reply.body == {"row_count": 1, "rows": [
        {"id": 1, "state": "open", "cost": "12345678901234567.89", "at": "2026-01-02T03:04:05"}]}
    assert send(driver, url, "QUERY", "ops/all").body["rows"] == [{"id": 1}, {"id": 2}]  # type: ignore[index, call-overload]
    assert send(driver, url, "QUERY", sql="SELECT id FROM tickets WHERE state = %s", params=["x' OR '1'='1"]).body["rows"] == []  # type: ignore[index, call-overload]


def test_a_query_changes_nothing(server: Any) -> None:
    driver, url = server
    bad = ["SELECT 1; DELETE FROM tickets", "SELECT 1; COMMIT; DELETE FROM tickets", "SELECT 1; ROLLBACK; DELETE FROM tickets; SELECT 1"]
    bad += ["WITH gone AS (DELETE FROM tickets RETURNING id) SELECT * FROM gone", "EXPLAIN ANALYZE DELETE FROM tickets"]
    for sql in bad:
        reply = send(driver, url, "QUERY", sql=sql)
        assert reply.effect == "none", sql
        reply = send(driver, url, "QUERY", sql=sql + " WHERE id = %s", params=[1])
        assert reply.effect == "none", sql
    assert states(server) == ["open", "open"]


def test_execute_gives_the_data_for_an_undo(server: Any) -> None:
    driver, url = server
    reply = send(driver, url, "EXECUTE", sql="UPDATE tickets SET state = %s WHERE id = %s", params=["closed", 1],
                 before="SELECT id, state FROM tickets WHERE id = %s", before_params=[1], expect_rows=1)
    assert reply.body == {"rows": [], "row_count": 1, "before": [{"id": 1, "state": "open"}]} and states(server) == ["closed", "open"]
    assert send(driver, url, "EXECUTE", "ops/close", params=[2]).effect == "applied" and states(server) == ["closed", "closed"]


def test_a_wrong_number_of_rows_or_an_error_changes_nothing(server: Any) -> None:
    driver, url = server
    reply = send(driver, url, "EXECUTE", sql="UPDATE tickets SET state = 'closed'", expect_rows=1)
    assert reply.effect == "none" and "changed 2 rows, not 1" in str(reply.body)
    assert send(driver, url, "EXECUTE", sql="INSERT INTO tickets VALUES (3, 'open', NULL, NULL), (1, 'twice', NULL, NULL)").effect == "none"
    assert send(driver, url, "EXECUTE", sql="DELETE FROM tickets; DELETE FROM tickets").effect == "none"
    assert states(server) == ["open", "open"]


def test_a_wrong_password_is_not_shown(server: Any) -> None:
    driver, url = server
    with pytest.raises(BlockedRequest, match="no connection") as error:
        send(driver, url, "QUERY", secret="wrong-password", sql="SELECT 1")
    assert "wrong-password" not in str(error.value)


def test_a_slow_statement_stops(server: Any) -> None:
    driver, url = server
    slow = "SELECT pg_sleep(20)" if isinstance(driver, PostgresDriver) else "SELECT SLEEP(20)"
    assert send(driver, url, "QUERY", timeout=1, sql=slow).effect == "none"


@pytest.mark.parametrize(("op", "path", "args"), [
    ("DROP", "ops", {"sql": "SELECT 1"}), ("QUERY", "ops", {}), ("QUERY", "ops", {"sql": "DELETE FROM a"}), ("QUERY", "ops", {"sql": "/* x */ SELECT 1"}),
    ("QUERY", "ops", {"sql": "SET x = 1"}), ("EXECUTE", "ops", {"sql": "COMMIT"}), ("QUERY", "ops", {"sql": "SELECT 1", "expect_rows": 1}),
    ("QUERY", "ops", {"sql": ["SELECT 1"]}), ("QUERY", "ops", {"sql": "SELECT 1", "params": "x"}), ("QUERY", "ops/other", {}), ("QUERY", "", {"sql": "SELECT 1"}),
    ("QUERY", "ops/all", {"sql": "SELECT 2"}), ("EXECUTE", "ops/close", {"before": "SELECT 1"}),
    ("EXECUTE", "ops", {"sql": "DELETE FROM a", "expect_rows": True}), ("EXECUTE", "ops", {"sql": "DELETE FROM a", "before": "DELETE FROM a"})])
def test_wrong_requests_are_refused(op: str, path: str, args: dict[str, Any]) -> None:
    for name, kind in DRIVERS.items():
        with pytest.raises(BlockedRequest):
            kind(statements=FIXED).canonicalize(Request("db", op, f"{name}://root@db.example.com/{path}", args))


def test_the_plan_sees_the_text_of_a_fixed_statement() -> None:
    driver = PostgresDriver(statements=FIXED)
    request = driver.canonicalize(Request("db", "execute", "postgres://root@db/ops/close", {"params": [1]}))
    assert request.args["sql"] == FIXED["close"] and driver.classify(request) == "mutate" and request.target.endswith("/ops/close")
    for url in ("postgres://root:pw@db/ops", "postgres://db/ops", "mysql://root@db/ops"):
        with pytest.raises(BlockedRequest, match="base_url"):
            driver.canonicalize(Request("db", "QUERY", url, {"sql": "SELECT 1"}))
    with pytest.raises(BlockedRequest, match="starts with"):  # MySQL cannot roll it back
        MysqlDriver().canonicalize(Request("db", "EXECUTE", "mysql://root@db/ops", {"sql": "DROP TABLE a"}))
    with pytest.raises(ValueError, match="tls"):
        PostgresDriver(tls="maybe")


@pytest.mark.parametrize("text", [
    "SELECT 1 INTO OUTFILE '/x'", "SELECT 1 INTO/**/OUTFILE '/x'", "SELECT 1 INTO -- a\nDUMPFILE '/x'", "SELECT 1 INTO /*!80000OUTFILE*/ '/x'", "WITH a AS (SELECT 1) SELECT * FROM a INTO/**/outfile '/x'"])
def test_a_statement_of_mysql_writes_no_file(text: str) -> None:
    """A read-only transaction does not stop it, thus the driver refuses the word."""
    for op, args in (("QUERY", {"sql": text}), ("EXECUTE", {"sql": "DELETE FROM a", "before": text})):
        with pytest.raises(BlockedRequest, match="cannot write a file"):
            MysqlDriver().canonicalize(Request("db", op, "mysql://root@db/ops", args))
    MysqlDriver().canonicalize(Request("db", "QUERY", "mysql://root@db/ops", {"sql": "SELECT layoutfile, outfile_id FROM a"}))


class Cursor:
    description, rowcount = [("a",)], 1

    def __init__(self, *rows: Any) -> None:
        self.rows = rows

    def execute(self, sql: str, params: Any = None) -> None: ...

    def fetchmany(self, count: int) -> Any:
        return self.rows


def test_each_result_is_json_with_a_limit() -> None:
    assert _rows(Cursor((float("nan"),), (float("-inf"),), (1.5,)), "", [])["rows"] == [{"a": "nan"}, {"a": "-inf"}, {"a": 1.5}]
    with pytest.raises(Failed, match="Select less"):
        _rows(Cursor(("x" * MAX_RESULT,)), "", [])


def test_a_table_without_transactions_keeps_its_change(server: Any) -> None:
    driver, url = server
    if isinstance(driver, PostgresDriver):
        pytest.skip("each table of Postgres has transactions")
    import pymysql
    host, _, port = os.environ["UNOP_TEST_MYSQL"].partition(":")
    with pymysql.connect(host=host, port=int(port), user="root", password="test", database="ops", autocommit=True) as connection:
        cursor = connection.cursor()
        cursor.execute("DROP TABLE IF EXISTS old")
        cursor.execute("CREATE TABLE old (id int) ENGINE=MyISAM")
        cursor.execute("INSERT INTO old VALUES (1)")
    assert send(driver, url, "EXECUTE", sql="UPDATE old SET id = 2", expect_rows=5).effect == "unknown"
    assert send(driver, url, "EXECUTE", sql="UPDATE tickets SET state = 'x'", expect_rows=5).effect == "none"
