"""The tests with PostgreSQL need UNOP_TEST_PGVECTOR: HOST:PORT of a server with pgvector. The user is postgres, the password is test."""

import asyncio
import base64
import json
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop.policy import Layer, decide
from unop_vector import VectorDriver

LOCAL = "sqlite://local"


class Shop:
    """One store, and a short way to send a request."""

    def __init__(self, driver: VectorDriver, base: str) -> None:
        self.driver, self.base = driver, base

    def __call__(self, op: str, path: str, **args: Any) -> Response:
        request = self.driver.canonicalize(Request("kb", op, f"{self.base}/{path}", args))
        return asyncio.run(self.driver.send(request, "test", "call-key", 10))

    def add(self, name: str, *rows: tuple[str, list[float]], **more: Any) -> Response:
        return self("UPSERT", f"collection/{name}", items=[{"id": id, "text": f"text of {id}", "metadata": {"tag": id}} for id, _ in rows], vectors=[vector for _, vector in rows], **more)

    def ids(self, name: str, vector: list[float], **args: Any) -> list[str]:
        body: Any = self("SEARCH", f"collection/{name}", vector=vector, **args).body
        return [match["id"] for match in body["matches"]]


@pytest.fixture(params=["sqlite", "postgres"])
def shop(request: Any, tmp_path: Path) -> Shop:
    if request.param == "sqlite":
        return Shop(VectorDriver(path=str(tmp_path / "new/kb.db")), LOCAL)
    address = os.environ.get("UNOP_TEST_PGVECTOR")
    if not address:
        pytest.skip("no PostgreSQL with pgvector")
    import psycopg
    host, _, port = address.partition(":")
    with psycopg.connect(host=host, port=int(port), user="postgres", password="test", dbname="postgres", autocommit=True) as connection:
        connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
        connection.execute("DROP TABLE IF EXISTS unop_items, unop_collections")
    return Shop(VectorDriver(), f"postgres://postgres@{address}")


def test_search_gives_the_nearest_items_with_their_origin(shop: Shop) -> None:
    assert shop.add("docs", ("a", [1, 0, 0]), ("b", [1, 1, 0]), ("c", [0, 0, 5]), model="m1").effect == "applied"
    body: Any = shop("SEARCH", "collection/docs", vector=[2, 0, 0], limit=2, model="m1").body
    assert [(match["id"], match["score"]) for match in body["matches"]] == [("a", 1.0), ("b", 0.707107)]
    first = body["matches"][0]
    assert first["text"] == "text of a" and first["metadata"] == {"tag": "a"} and first["written_by"] == "call-key" and first["revision"] == 1 and len(first["sha256"]) == 64
    assert (body["compared"], body["dimensions"], body["model"], body["revision"], body["metric"]) == (3, 3, "m1", 1, "cosine")
    assert shop.ids("docs", [1, 0, 0], min_score=0.9) == ["a"] and shop.ids("docs", [1, 0, 0], filter={"tag": "b"}) == ["b"] and shop.ids("docs", [1, 0, 0], filter={"tag": "x"}) == []


def test_a_collection_does_not_see_a_different_one(shop: Shop) -> None:
    shop.add("public_kb", ("a", [1, 0]))
    shop.add("hr_payroll", ("a", [1, 0]), ("salary", [1, 0]))
    assert shop.ids("public_kb", [1, 0]) == ["a"]
    names: Any = shop("LIST_COLLECTIONS", "collection/public_*").body
    assert [row["name"] for row in names["collections"]] == ["public_kb"] and names["collections"][0]["items"] == 1
    names = shop("LIST_COLLECTIONS", "collection/public_kb").body
    assert [row["name"] for row in names["collections"]] == ["public_kb"]


def test_the_undo_of_an_upsert_puts_the_old_items_back(shop: Shop) -> None:
    shop.add("docs", ("a", [1, 0]), model="m")
    changed: Any = shop("UPSERT", "collection/docs", items=[{"id": "a", "text": "poison"}, {"id": "b"}], vectors=[[0, 1], [0, 1]], model="m").body
    assert changed["undo"]["delete"] == {"ids": ["b"]} and changed["undo"]["upsert"]["items"] == [{"id": "a", "text": "text of a", "metadata": {"tag": "a"}}]
    assert shop("DELETE", "collection/docs", **changed["undo"]["delete"]).effect == "applied" and shop("UPSERT", "collection/docs", **changed["undo"]["upsert"]).effect == "applied"
    body: Any = shop("SEARCH", "collection/docs", vector=[1, 0]).body
    assert [(match["id"], match["text"], match["score"]) for match in body["matches"]] == [("a", "text of a", 1.0)]
    gone: Any = shop("DELETE", "collection/docs", ids=["a", "a", "none"]).body
    assert gone["count"] == 1 and gone["undo"]["delete"] is None
    assert shop("SEARCH", "collection/docs", vector=[1, 0]).effect == "none"  # an empty collection does not exist
    assert shop("UPSERT", "collection/docs", **gone["undo"]["upsert"]).effect == "applied" and shop.ids("docs", [1, 0]) == ["a"]


def test_vectors_that_are_not_comparable_are_refused_and_nothing_changes(shop: Shop) -> None:
    for op, args in (("SEARCH", {"vector": [1]}), ("DELETE", {"ids": ["a"]})):
        assert "no collection" in str(shop(op, "collection/docs", **args).body)
    assert shop("LIST_COLLECTIONS", "collection/*").body == {"collections": []}
    shop.add("docs", ("a", [1, 0]), model="m1")
    assert "2 dimensions" in str(shop.add("docs", ("b", [1, 0, 0]), model="m1").body) and "model m1" in str(shop.add("docs", ("b", [1, 0]), model="m2").body)
    assert "2 dimensions" in str(shop("SEARCH", "collection/docs", vector=[1]).body) and "model m1" in str(shop("SEARCH", "collection/docs", vector=[1, 0], model="m2").body)
    assert shop.ids("docs", [1, 0]) == ["a"] and shop("LIST_COLLECTIONS", "collection/*").body["collections"][0]["revision"] == 1  # type: ignore[index, call-overload]


def test_text_is_data_and_not_sql(shop: Shop) -> None:
    bad = "'); DROP TABLE unop_items; --"
    shop("UPSERT", "collection/docs", items=[{"id": bad, "text": bad, "metadata": {bad: bad, "ü": [1, {"a": None}]}}], vectors=[[1.5]])
    body: Any = shop("SEARCH", "collection/docs", vector=[1], filter={bad: bad}).body
    assert body["matches"][0]["id"] == bad and body["matches"][0]["metadata"] == {bad: bad, "ü": [1, {"a": None}]}


def test_two_first_writes_at_the_same_time(shop: Shop) -> None:
    replies: list[Response] = []
    threads = [threading.Thread(target=lambda n=n: replies.append(shop.add("docs", (f"i{n}", [1, n])))) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [reply.effect for reply in replies] == ["applied"] * 8, replies
    assert sorted(reply.body["revision"] for reply in replies) == list(range(1, 9)) and len(shop.ids("docs", [1, 1])) == 8  # type: ignore[index, call-overload, type-var]


def test_a_vector_can_be_base64_of_float32(tmp_path: Path) -> None:
    shop = Shop(VectorDriver(path=str(tmp_path / "kb.db")), LOCAL)
    vector: Any = base64.b64encode(struct.pack("<3f", 0.5, 0, 0)).decode()
    shop.add("docs", ("a", vector))
    assert shop.ids("docs", vector) == ["a"] and shop.ids("docs", [1, 0, 0]) == ["a"]


@pytest.mark.parametrize("path", ["", "docs", "collection", "collection/", "collection/A", "collection/a/b", "collection/../a", "collection/a*", "collection/*", "collection/a%2fb", "collections/a", "collection/a b", "collection/ü"])
def test_a_wrong_path_is_refused(path: str) -> None:
    cases: list[tuple[str, Any]] = [("SEARCH", {"vector": [1]}), ("DELETE", {"ids": ["a"]}), ("UPSERT", {"items": [{"id": "a"}], "vectors": [[1]]})]
    for op, args in cases:
        with pytest.raises(BlockedRequest):
            VectorDriver().canonicalize(Request("kb", op, f"{LOCAL}/{path}", args))


GOOD: Any = {"items": [{"id": "a"}], "vectors": [[1]]}


@pytest.mark.parametrize(("op", "args"), [
    ("SEARCH", {}), ("SEARCH", {"vector": []}), ("SEARCH", {"vector": [0, 0]}), ("SEARCH", {"vector": [float("nan")]}), ("SEARCH", {"vector": [True]}), ("SEARCH", {"vector": [1e200, 1e200]}),
    ("SEARCH", {"vector": "AAA"}), ("SEARCH", {"vector": [1] * 16_001}), ("SEARCH", {"vector": [1], "limit": 0}), ("SEARCH", {"vector": [1], "limit": 101}), ("SEARCH", {"vector": [1], "min_score": 2}),
    ("SEARCH", {"vector": [1], "filter": {"a": {}}}), ("SEARCH", {"vector": [1], "where": 1}), ("UPSERT", {}), ("UPSERT", GOOD | {"vectors": []}), ("UPSERT", GOOD | {"items": [{"id": ""}]}),
    ("UPSERT", GOOD | {"items": [{"id": "a", "x": 1}]}), ("UPSERT", GOOD | {"items": [{"id": "a", "text": "x" * 100_001}]}), ("UPSERT", GOOD | {"items": [{"id": "a", "metadata": {"a": "x" * 17_000}}]}),
    ("UPSERT", {"items": [{"id": "a"}] * 2, "vectors": [[1], [1]]}), ("UPSERT", {"items": [{"id": "a"}, {"id": "b"}], "vectors": [[1], [1, 2]]}), ("UPSERT", GOOD | {"model": 1}),
    ("UPSERT", GOOD | {"items": [{"id": "a", "text": "a\0"}]}), ("DELETE", {}), ("DELETE", {"ids": []}), ("DELETE", {"ids": [1]}), ("DROP", {})])
def test_a_wrong_argument_is_refused(op: str, args: dict[str, Any]) -> None:
    with pytest.raises(BlockedRequest):
        VectorDriver().canonicalize(Request("kb", op, f"{LOCAL}/collection/a", args))


def test_the_policy_decides_for_each_collection() -> None:
    layers = [Layer("operator", {"connections": {"kb": {"type": "vector", "base_url": LOCAL, "methods": ["SEARCH", "LIST_COLLECTIONS", "UPSERT", "DELETE"], "paths": ["collection/public_*"]}}})]
    driver = VectorDriver()

    def gate(op: str, name: str, **args: Any) -> str:
        request = driver.canonicalize(Request("kb", op, f"{LOCAL}/collection/{name}", args))
        return decide(layers, request, driver.classify(request)).gate
    assert [gate("SEARCH", "public_kb", vector=[1]), gate("LIST_COLLECTIONS", "public_*"), gate("UPSERT", "public_kb", **GOOD), gate("DELETE", "public_kb", ids=["a"])] == ["allow", "allow", "ask", "ask"]
    assert [gate("SEARCH", "hr_payroll", vector=[1]), gate("UPSERT", "hr_payroll", **GOOD), gate("LIST_COLLECTIONS", "*"), gate("LIST_COLLECTIONS", "hr_*"), gate("LIST_COLLECTIONS", "public*")] == ["deny"] * 5


def test_the_approval_shows_the_texts_before_the_numbers() -> None:
    made = VectorDriver().canonicalize(Request("kb", "UPSERT", f"{LOCAL}/collection/a", {"vectors": [[1]], "items": [{"id": "a"}], "model": "m"}))
    assert list(made.args) == ["model", "items", "vectors"]


def test_a_read_makes_no_file_and_a_damaged_file_is_an_error(tmp_path: Path) -> None:
    shop = Shop(VectorDriver(path=str(tmp_path / "kb.db")), LOCAL)
    assert shop("SEARCH", "collection/a", vector=[1]).effect == "none" and not list(tmp_path.iterdir())
    shop.add("a", ("x", [1]))
    assert (tmp_path / "kb.db").stat().st_mode & 0o77 == 0
    (tmp_path / "kb.db").write_bytes(b"not a database" * 100)
    assert shop("SEARCH", "collection/a", vector=[1]).effect == "none"


def test_an_error_in_the_middle_changes_nothing(tmp_path: Path) -> None:
    shop = Shop(VectorDriver(path=str(tmp_path / "kb.db")), LOCAL)
    shop.add("a", ("x", [1]))
    with sqlite3.connect(tmp_path / "kb.db") as db:
        db.execute("CREATE TRIGGER stop BEFORE INSERT ON unop_items WHEN NEW.id = 'z' BEGIN SELECT RAISE(ABORT, 'disk'); END")
    reply = shop.add("a", ("x", [-1]), ("y", [1]), ("z", [1]))
    assert reply.effect == "none" and shop.ids("a", [1]) == ["x"]


def test_ten_thousand_vectors(tmp_path: Path) -> None:
    shop = Shop(VectorDriver(path=str(tmp_path / "kb.db")), LOCAL)
    for start in range(0, 10_000, 1000):
        shop.add("a", *((f"i{n}", [1.0, n / 10_000, *[0.01] * 382]) for n in range(start, start + 1000)))
    begin = time.monotonic()
    assert shop.ids("a", [1.0, 0.5, *[0.01] * 382], limit=1) == ["i5000"]
    assert time.monotonic() - begin < 5


FLOW = '''\
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-vector"]
# ///
from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("put_back")
async def put_back(ctx: StepContext, data: dict) -> None:
    if data["undo"]["delete"]:
        await ctx.request("kb", "DELETE", data["path"], **data["undo"]["delete"])
    if data["undo"]["upsert"]:
        await ctx.request("kb", "UPSERT", data["path"], **data["undo"]["upsert"])


@wf.step("learn")
async def learn(ctx: StepContext) -> int:
    path = f"collection/{ctx.vars['name']}"
    reply = await ctx.request("kb", "UPSERT", path, items=[{"id": "a", "text": "new"}, {"id": "b", "text": "new"}], vectors=[[1, 0], [0, 1]], undo="put_back")
    ctx.record_undo(reply.call_id, {"path": path, "undo": reply.body["undo"]})
    return reply.body["revision"]


@wf.step("find")
async def find(ctx: StepContext) -> dict:
    return (await ctx.request("kb", "SEARCH", f"collection/{ctx.vars['name']}", vector=[1, 0], limit=1)).body
'''


def test_a_run_a_replay_and_a_rollback(tmp_path: Path) -> None:
    table = f'type = "vector"\nbase_url = "{LOCAL}"\nmethods = ["SEARCH", "UPSERT", "DELETE"]\npaths = ["collection/public_*"]\n'
    (tmp_path / "config.toml").write_text(f'[workflow]\nname = "learn"\n[connections.kb]\n{table}')
    (tmp_path / "workflow.py").write_text(FLOW)
    rules = tmp_path / ".config/unop/policy.toml"
    rules.parent.mkdir(parents=True)
    rules.write_text(f'[connections.kb]\n{table}gates = {{ UPSERT = "allow", DELETE = "allow" }}\n[plugins.vector]\npath = "kb.db"\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}

    def cli(*args: str, code: int = 0) -> str:
        done = subprocess.run([sys.executable, *args], cwd=tmp_path, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        assert done.returncode == code, done.stdout + done.stderr
        return done.stdout + done.stderr
    cli("-c", "import pathlib; from unop import manifest, policy; m = manifest.load(pathlib.Path('workflow.py')); "
              "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))")
    shop = Shop(VectorDriver(path=str(tmp_path / "kb.db")), LOCAL)
    shop.add("public_kb", ("a", [0, 1]))
    assert "path collection/hr_payroll is not permitted" in cli("-m", "unop.cli", "run", "workflow.py", "--var", "name=hr_payroll", code=1)
    run_id = cli("-m", "unop.cli", "run", "workflow.py", "--json", "--var", "name=public_kb").split('"run_id": "')[1].split('"')[0]
    with sqlite3.connect(tmp_path / ".runtime/journal.db") as journal:
        [(output,)] = journal.execute("SELECT output FROM step_attempts WHERE step_id = 'find'").fetchall()
    [match] = json.loads(output)["matches"]
    assert (match["text"], match["score"], match["revision"]) == ("new", 1.0, 2) and match["written_by"] != "call-key"
    assert "HIT" in cli("-m", "unop.cli", "replay", run_id)
    cli("-m", "unop.cli", "rollback", run_id)
    assert shop.ids("public_kb", [0, 1]) == ["a"] and shop("SEARCH", "collection/public_kb", vector=[0, 1]).body["matches"][0]["text"] == "text of a"  # type: ignore[index, call-overload]
