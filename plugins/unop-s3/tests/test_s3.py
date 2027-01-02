"""The tests with a server need UNOP_TEST_S3: HOST:PORT of an S3 server, with the key pair of KEYS."""

import asyncio
import base64
import datetime
import hashlib
import os
import struct
import subprocess
import sys
import threading
import uuid
import zlib
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop.policy import Layer, decide
from unop_s3 import Keys, S3Driver, canonical_query, region, sign

EXAMPLE = Keys("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")  # the public example of the AWS documentation
KEYS = "unop-test-access:unop-test-secret-key"
BUCKET = "unop-test"
PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n" + bytes(range(256))


def png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0\xff\0\0\0\xff\0\0\0\0\xff\xff\xff\xff")) + chunk(b"IEND", b"")


@pytest.mark.parametrize(("method", "path", "query", "headers", "data", "signature"), [
    ("GET", "/test.txt", {}, {"Range": "bytes=0-9"}, b"", "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"),
    ("PUT", "/test$file.text", {}, {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"}, b"Welcome to Amazon S3.",
     "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"),
    ("GET", "/", {"lifecycle": ""}, {}, b"", "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
    ("GET", "/", {"prefix": "J", "max-keys": "2"}, {}, b"", "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7")])
def test_the_signatures_of_the_aws_documentation(method: str, path: str, query: dict[str, str], headers: dict[str, str], data: bytes, signature: str) -> None:
    now = datetime.datetime(2013, 5, 24, tzinfo=datetime.UTC)
    sent = sign(method, "examplebucket.s3.amazonaws.com", path, query, headers, data, EXAMPLE, "us-east-1", now)
    assert sent["Authorization"].endswith(f"Signature={signature}")
    if not data:
        assert sent["x-amz-content-sha256"] == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_the_query_has_the_order_and_the_encoding_of_the_specification() -> None:
    assert canonical_query({"prefix": "a b/ü+~", "delimiter": "/", "Z": "", "a": "="}) == "Z=&a=%3D&delimiter=%2F&prefix=a%20b%2F%C3%BC%2B~"


@pytest.mark.parametrize(("host", "expected"), [
    ("s3.eu-central-1.amazonaws.com", "eu-central-1"), ("s3.us-gov-west-1.amazonaws.com", "us-gov-west-1"), ("s3.dualstack.us-west-2.amazonaws.com", "us-west-2"),
    ("s3.amazonaws.com", "us-east-1"), ("abc.r2.cloudflarestorage.com", "auto"), ("storage.googleapis.com", "auto"), ("minio.example.com:9000", "us-east-1")])
def test_the_region_comes_from_the_host(host: str, expected: str) -> None:
    assert region(host) == expected


def request(op: str, path: str, base: str = "https://s3.example.com", **args: Any) -> Request:
    return S3Driver().canonicalize(Request("files", op, f"{base}/{path}", args))


@pytest.mark.parametrize("path", [
    "", "Bad_Bucket/a", "127.0.0.1/a", "a..b/a", "docs", "docs/", "docs/a/", "docs//a", "docs//other/a", "docs/a\\..\\b", "docs/a/..;/b", "docs/..;x=1/b", "docs/%2e%2e/b",
    "docs/%252e%252e/b", "docs/a%2f..%2fb", "docs/a%00b", "docs/a\x00b", "docs/a\nb", "docs/../other/a", "docs/./a", "../docs/a", "docs/a%5cb", "docs/.. /b", "docs/" + "x" * 1025, "docs/a\ud800"])
def test_a_path_that_can_leave_the_bucket_or_the_prefix_is_refused(path: str) -> None:
    for op in ("GET", "HEAD", "PUT", "DELETE"):
        with pytest.raises(BlockedRequest):
            request(op, path, **({"text": "x"} if op == "PUT" else {}))
    if path not in ("docs", "docs/", "docs/a/"):
        with pytest.raises(BlockedRequest):
            request("LIST", path)


@pytest.mark.parametrize(("op", "args"), [
    ("PUT", {}), ("PUT", {"text": "a", "json": 1}), ("PUT", {"base64": "***"}), ("PUT", {"text": 1}), ("PUT", {"text": "a", "content_type": "a/b\r\nX: 1"}),
    ("PUT", {"text": "a", "metadata": {"a": "b\r\nX: 1"}}), ("PUT", {"text": "a", "metadata": {"a:b": "c"}}), ("PUT", {"text": "a", "metadata": {"a": "b" * 2048}}),
    ("PUT", {"text": "a", "metadata": {"a": "1", "A": "2"}}), ("PUT", {"text": "a", "sha256": "0"}), ("PUT", {"text": "a", "create_only": 1}), ("GET", {"range": "0-1"}),
    ("GET", {"as": "x"}), ("LIST", {"limit": 0}), ("LIST", {"limit": True}), ("LIST", {"after": 1}), ("POST", {}), ("COPY", {})])
def test_a_wrong_argument_is_refused(op: str, args: dict[str, Any]) -> None:
    with pytest.raises(BlockedRequest):
        request(op, "docs/a", **args)
    with pytest.raises(BlockedRequest, match="limit"):
        S3Driver(max_bytes=3).canonicalize(Request("files", "PUT", "https://s3.example.com/docs/a", {"text": "abcd"}))


def test_a_base_url_with_a_credential_or_a_different_scheme_is_refused() -> None:
    for base in ("https://key@s3.example.com", "s3://s3.example.com"):
        with pytest.raises(BlockedRequest, match="base_url"):
            request("GET", "docs/a", base)


def test_the_policy_holds_the_bucket_and_the_prefix() -> None:
    layers = [Layer("operator", {"connections": {"files": {"type": "s3", "base_url": "https://s3.example.com", "methods": ["GET", "LIST", "PUT", "DELETE"], "paths": ["docs/public/*"]}}})]
    driver = S3Driver()

    def gate(op: str, path: str, **args: Any) -> str:
        made = request(op, path, **args)
        return decide(layers, made, driver.classify(made)).gate
    assert [gate("GET", "docs/public/a b.pdf"), gate("LIST", "docs/public/"), gate("PUT", "docs/public/a", text=""), gate("DELETE", "docs/public/a")] == ["allow", "allow", "ask", "ask"]
    assert [gate("GET", path) for path in ("docs/private/a", "docs/publicity", "other/public/a", "docs-2/public/a")] == ["deny"] * 4
    assert [gate("LIST", path) for path in ("docs", "docs/", "docs/public", "docs/pub")] == ["deny"] * 4
    assert gate("HEAD", "docs/public/a") == "deny"


def test_the_approval_shows_the_size_and_the_digest() -> None:
    made = request("PUT", "docs/a.pdf", base64=base64.b64encode(PDF).decode(), content_type="application/pdf")
    assert made.args["size"] == len(PDF) and made.args["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert S3Driver().canonicalize(made) == made  # the kernel can do it again
    assert request("PUT", "docs/a", json={"a": "ü"}).args["content_type"] == "application/json"


def run(driver: S3Driver, base: str, op: str, path: str, secret: str = KEYS, **args: Any) -> Response:
    return asyncio.run(driver.send(driver.canonicalize(Request("files", op, f"{base}/{path}", args)), secret, "key", 10))


@pytest.fixture
def wrong() -> Iterator[tuple[str, list[Any]]]:
    """A server that gives one prepared answer: (status, headers, body)."""
    script: list[Any] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None: ...

        def do(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, headers, body = script.pop(0)
            if not status:
                return
            self.send_response(status)
            for name, value in ({"Content-Length": str(len(body))} | headers).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_PUT = do_DELETE = do_HEAD = do

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", script
    server.shutdown()
    server.server_close()


def test_an_error_has_no_key_and_the_correct_effect(wrong: Any) -> None:
    base, script = wrong
    driver = S3Driver(allow_private_network=True)
    access, _, secret = KEYS.partition(":")
    error = f"<Error><Code>InvalidAccessKeyId</Code><Message>{access} and {secret} are wrong</Message><AWSAccessKeyId>{access}</AWSAccessKeyId></Error>".encode()
    script[:] = [(403, {}, error), (500, {}, error), (503, {}, b"x"), (301, {"Location": "http://example.com"}, b""), (0, {}, b""), (0, {}, b"")]
    replies = [run(driver, base, "PUT", "docs/a", text="x") for _ in range(5)] + [run(driver, base, "GET", "docs/a")]
    assert [reply.effect for reply in replies] == ["none", "unknown", "unknown", "none", "unknown", "none"]
    assert access not in str(replies) and secret not in str(replies) and "InvalidAccessKeyId" in str(replies[0].body)


def test_an_answer_that_is_too_large_or_not_safe_xml_is_refused(wrong: Any) -> None:
    base, script = wrong
    driver = S3Driver(allow_private_network=True, max_bytes=10)
    script[:] = [(200, {}, b"x" * 11), (200, {"Content-Length": "100"}, b""), (200, {}, b'<!DOCTYPE a [<!ENTITY b "c">]><ListBucketResult/>'), (200, {}, b"<html></html>"), (200, {}, b"not xml")]
    assert [run(driver, base, "GET", "docs/a").effect for _ in range(2)] == ["none", "none"]
    assert [run(driver, base, "LIST", "docs/").effect for _ in range(3)] == ["none"] * 3


def test_a_private_address_and_a_wrong_secret_are_refused(wrong: Any) -> None:
    base, _ = wrong
    with pytest.raises(BlockedRequest, match="non-public"):
        run(S3Driver(), base, "GET", "docs/a")
    for secret in ("", "only-one", ":x", "x:"):
        with pytest.raises(BlockedRequest, match="ACCESS_KEY:SECRET_KEY"):
            run(S3Driver(allow_private_network=True), base, "GET", "docs/a", secret)


@pytest.fixture
def server() -> str:
    address = os.environ.get("UNOP_TEST_S3")
    if not address:
        pytest.skip("no S3 server")
    return f"http://{address}"


KEY_NAMES = ["a.txt", "a b+c&d=e?f#g%h.txt", "ü/日本/ß~!*'(),;:@$.txt", "folder/é.json", "q=1&versionId=null"]


def test_live_all_types_and_names(server: str) -> None:
    driver, prefix = S3Driver(allow_private_network=True), f"docs/{uuid.uuid4().hex}"
    files = [("r.pdf", PDF, "application/pdf"), ("p.png", png(), "image/png"), ("empty.bin", b"", "application/octet-stream"), ("s.wav", b"RIFF" + bytes(64), "audio/wav"),
             ("t.parquet", b"PAR1\0\xffPAR1", "application/vnd.apache.parquet"), ("w.docx", b"PK\3\4" + bytes(9), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]
    for name, data, media in files:
        put = run(driver, server, "PUT", f"{BUCKET}/{prefix}/{name}", base64=base64.b64encode(data).decode(), content_type=media, metadata={"Team": "field  ops", "run-id": "7"})
        assert put.effect == "applied", put
        body: Any = run(driver, server, "GET", f"{BUCKET}/{prefix}/{name}").body
        assert base64.b64decode(body["base64"]) == data and body["content_type"] == media and body["sha256"] == put.body["sha256"]  # type: ignore[index, call-overload]
        head: Any = run(driver, server, "HEAD", f"{BUCKET}/{prefix}/{name}").body
        assert head["size"] == len(data) and head["metadata"]["run-id"] == "7" and head["etag"] == put.body["etag"]  # type: ignore[index, call-overload]
    for name in KEY_NAMES:
        assert run(driver, server, "PUT", f"{BUCKET}/{prefix}/n/{name}", json={"name": name}).effect == "applied", name
        body = run(driver, server, "GET", f"{BUCKET}/{prefix}/n/{name}").body
        assert body["text"] == f'{{"name": "{name}"}}', name
    listed: Any = run(driver, server, "LIST", f"{BUCKET}/{prefix}/n/").body
    assert sorted(item["key"] for item in listed["objects"]) == sorted(f"{prefix}/n/{name}" for name in KEY_NAMES) and listed["next"] is None
    folders: Any = run(driver, server, "LIST", f"{BUCKET}/{prefix}/", delimiter="/").body
    assert folders["prefixes"] == [f"{prefix}/n/"] and len(folders["objects"]) == len(files)
    found: list[Any] = []
    after: dict[str, Any] = {}
    while True:
        page: Any = run(driver, server, "LIST", f"{BUCKET}/{prefix}/", limit=2, **after).body
        found += page["objects"]
        if not page["next"]:
            break
        after = {"after": page["next"]}
    assert len(found) == len(files) + len(KEY_NAMES)
    for item in found:
        assert run(driver, server, "DELETE", f"{BUCKET}/{item['key']}").effect == "applied"
    assert run(driver, server, "LIST", f"{BUCKET}/{prefix}/").body["objects"] == []  # type: ignore[index, call-overload]


def test_live_refusals(server: str) -> None:
    driver, path = S3Driver(allow_private_network=True), f"{BUCKET}/docs/{uuid.uuid4().hex}"
    assert run(driver, server, "PUT", path, text="one", create_only=True).effect == "applied"
    again = run(driver, server, "PUT", path, text="two", create_only=True)
    assert (again.effect, again.status) == ("none", 412) and run(driver, server, "GET", path).body["text"] == "one"  # type: ignore[index, call-overload]
    assert run(S3Driver(allow_private_network=True, max_bytes=2), server, "GET", path).effect == "none"
    run(driver, server, "DELETE", path)
    assert (run(driver, server, "GET", path).status, run(driver, server, "GET", "unop-no-such-bucket/a").status) == (404, 404)
    bad = run(driver, server, "GET", path, KEYS + "x")
    assert (bad.effect, bad.status) == ("none", 403) and "SignatureDoesNotMatch" in str(bad.body)


FLOW = '''\
# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-s3"]
# ///
import base64

from unop import StepContext, Workflow

wf = Workflow()


@wf.undo("remove")
async def remove(ctx: StepContext, data: dict) -> None:
    await ctx.request("files", "DELETE", data["path"])


@wf.step("save")
async def save(ctx: StepContext) -> str:
    path = str(ctx.vars["path"])
    reply = await ctx.request("files", "PUT", path, base64=base64.b64encode(b"%PDF-1.7 \\xff").decode(), content_type="application/pdf", undo="remove")
    ctx.record_undo(reply.call_id, {"path": path})
    return reply.body["sha256"]
'''


def test_live_the_undo_deletes_the_object_and_no_key_is_in_the_journal(server: str, tmp_path: Path) -> None:
    table = f'type = "s3"\nbase_url = "{server}"\nmethods = ["PUT", "DELETE"]\npaths = ["{BUCKET}/reports/*"]\nsecret_ref = "env://S3_KEYS"\n'
    (tmp_path / "config.toml").write_text(f'[workflow]\nname = "save-report"\n[connections.files]\n{table}')
    (tmp_path / "workflow.py").write_text(FLOW)
    rules = tmp_path / ".config/unop/policy.toml"
    rules.parent.mkdir(parents=True)
    rules.write_text(f'[connections.files]\n{table}gates = {{ PUT = "allow", DELETE = "allow" }}\n[plugins.s3]\nallow_private_network = true\n')
    accept = ("import pathlib; from unop import manifest, policy; m = manifest.load(pathlib.Path('workflow.py')); "
              "policy.accept(policy.Acceptance(m.workflow_path, m.manifest_digest, m.code_digest))")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "S3_KEYS": KEYS}

    def cli(*args: str, code: int = 0) -> str:
        done = subprocess.run([sys.executable, *args], cwd=tmp_path, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        assert done.returncode == code, done.stdout + done.stderr
        return done.stdout + done.stderr
    cli("-c", accept)
    driver, name = S3Driver(allow_private_network=True), f"{uuid.uuid4().hex}.pdf"
    refused = cli("-m", "unop.cli", "run", "workflow.py", "--var", f"path={BUCKET}/private/{name}", code=1)
    assert "is not permitted" in refused and run(driver, server, "HEAD", f"{BUCKET}/private/{name}").status == 404
    out = cli("-m", "unop.cli", "run", "workflow.py", "--json", "--var", f"path={BUCKET}/reports/{name}")
    assert run(driver, server, "GET", f"{BUCKET}/reports/{name}").body["content_type"] == "application/pdf"  # type: ignore[index, call-overload]
    run_id = out.split('"run_id": "')[1].split('"')[0]
    cli("-m", "unop.cli", "rollback", run_id)
    assert run(driver, server, "HEAD", f"{BUCKET}/reports/{name}").status == 404
    kept = b"".join(path.read_bytes() for path in (tmp_path / ".runtime").rglob("*") if path.is_file())
    assert not any(part.encode() in kept for part in KEYS.split(":")) and b"AWS4-HMAC" not in kept
