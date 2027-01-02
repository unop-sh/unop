"""connection:s3 for S3-compatible object storage: AWS S3, Cloudflare R2, MinIO, Google Cloud Storage, and Ceph.

It signs with AWS Signature Version 4 from the standard library, and connects as the HTTP driver of the kernel does: one resolved address, TLS
for the original host name, no redirect. The target is https://HOST/BUCKET/KEY with the key as plain text, thus the policy sees the real key.
"""

import asyncio
import base64
import binascii
import datetime
import hashlib
import hmac
import http.client
import json
import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Mapping
from typing import Any, NamedTuple
from urllib.parse import quote, unquote, unquote_plus, urlsplit

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.http import HttpDriver
from unop.defaults.secrets import Redactor
from unop.policy import split

MAX_BYTES = 10 * 1024 * 1024
MAX_KEYS = 1000
MAX_METADATA = 2048  # bytes of all names and values. The limit of AWS
MAX_XML = 16 * 1024 * 1024
BUCKET = re.compile(r"(?!\d+\.\d+\.\d+\.\d+$)(?!.*\.\.)[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
MEDIA = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:; ?[A-Za-z0-9_-]+=[A-Za-z0-9_.+\"-]+)*")
TEXTUAL = re.compile(r"text/.*|application/(?:.*\+)?(?:json|xml|yaml|x-yaml|toml|javascript|x-ndjson)", re.I)
CONTENT = ("text", "json", "base64")
ARGS: dict[str, set[str]] = {"GET": {"version_id", "as"}, "HEAD": {"version_id"}, "LIST": {"delimiter", "limit", "after"},
                             "PUT": {*CONTENT, "content_type", "metadata", "create_only", "size", "sha256"}, "DELETE": {"version_id"}}


class Keys(NamedTuple):
    access: str
    secret: str
    token: str = ""


class S3Driver(HttpDriver):
    """The table [plugins.s3]. region: the default comes from the host. max_bytes: the limit for one object, up or down."""

    idempotent = False  # a repeated PUT with create_only gives 412, and the first one was applied
    operations = tuple(ARGS)

    def __init__(self, *, region: str = "", max_bytes: int = MAX_BYTES, allow_private_network: bool = False, allow_insecure_http: bool = False) -> None:
        if max_bytes < 1 or not re.fullmatch(r"[a-z0-9-]*", region):
            raise ValueError("max_bytes must be more than 0, and region a name such as eu-central-1")
        super().__init__(allow_private_network=allow_private_network, allow_insecure_http=allow_insecure_http)
        self._region, self._max = region, max_bytes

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
        if not base.startswith(("https://", "http://")) or "@" in base:
            raise BlockedRequest(f"{where} base_url must be https://HOST of the storage, without a bucket and without credentials")
        bucket, slash, key = path.partition("/")
        if not BUCKET.fullmatch(bucket):
            raise BlockedRequest(f"{where} the path starts with the bucket: BUCKET/KEY. {bucket[:80]!r} is not a bucket name")
        if problem := _unsafe(key, op == "LIST"):
            raise BlockedRequest(f"{where} {problem}")
        for name in ("version_id", "delimiter", "after"):
            if name in args and (not isinstance(args[name], str) or not args[name]):
                raise BlockedRequest(f"{where} {name} must be a text")
        if args.get("as", "text") not in ("text", "base64"):
            raise BlockedRequest(f"{where} as must be text or base64")
        if "limit" in args and (type(args["limit"]) is not int or not 1 <= args["limit"] <= MAX_KEYS):
            raise BlockedRequest(f"{where} limit must be 1 to {MAX_KEYS}")
        if op == "PUT":
            args = self._content(where, args)
        return raw._replace(op=op, args=args, target=f"{base}/{bucket}{slash}{key}")

    def _content(self, where: str, args: dict[str, Any]) -> dict[str, Any]:
        """Check the content, and add its size and SHA-256: the approval shows them, and the journal keeps them."""
        if len([name for name in CONTENT if name in args]) != 1:
            raise BlockedRequest(f"{where} PUT needs one of {', '.join(CONTENT)}")
        data = _bytes(where, args)
        if len(data) > self._max:
            raise BlockedRequest(f"{where} the object has {len(data)} bytes. The limit is {self._max}: max_bytes in [plugins.s3]")
        facts = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if any(args.get(name, value) != value for name, value in facts.items()):
            raise BlockedRequest(f"{where} the content does not have the given size or sha256")
        media = args.get("content_type", "application/json" if "json" in args else "text/plain; charset=utf-8" if "text" in args else "application/octet-stream")
        if not isinstance(media, str) or not MEDIA.fullmatch(media):
            raise BlockedRequest(f"{where} content_type must be a media type such as application/pdf")
        metadata = args.get("metadata", {})
        if not isinstance(metadata, dict) or not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", name) and re.fullmatch(r"(?:[!-~](?:[ -~]*[!-~])?)?", value)
                                                     for name, value in metadata.items()):
            raise BlockedRequest(f"{where} metadata must be an object with plain names and printable ASCII texts")
        if sum(len(name) + len(value) for name, value in metadata.items()) > MAX_METADATA or len({name.lower() for name in metadata}) < len(metadata):
            raise BlockedRequest(f"{where} metadata has more than {MAX_METADATA} bytes, or the same name two times")
        if not isinstance(args.get("create_only", False), bool):
            raise BlockedRequest(f"{where} create_only must be true or false")
        first = facts | {"content_type": media}  # a person reads the approval from the left, and the content can be long
        return first | {name: args[name] for name in sorted(args.keys() - first.keys(), key=lambda name: (name in CONTENT, name))}

    def classify(self, req: Request) -> Risk:
        return "mutate" if req.op.upper() in ("PUT", "DELETE") else "read"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        return await asyncio.to_thread(self._exchange, req, secret, timeout_s)

    def _exchange(self, req: Request, secret: str | None, timeout_s: float) -> Response:
        keys = Keys(*(secret or "").split(":", 2)) if (secret or "").count(":") else None
        if keys is None or not keys.access or not keys.secret:
            raise BlockedRequest(f"{req.connection}: the secret must be ACCESS_KEY:SECRET_KEY, or ACCESS_KEY:SECRET_KEY:SESSION_TOKEN")
        clean = Redactor(keys).redact
        args: Any = req.args
        base, path = split(req.target)
        bucket, _, key = path.partition("/")
        query: dict[str, str] = {}
        headers: dict[str, str] = {}
        data = b""
        if req.op == "LIST":
            query = {"list-type": "2", "encoding-type": "url", "prefix": key, "max-keys": str(args.get("limit", MAX_KEYS))}
            query |= {"delimiter": args["delimiter"]} if "delimiter" in args else {}
            query |= {"continuation-token": args["after"]} if "after" in args else {}
            path = f"/{bucket}"
        else:
            path = f"/{bucket}/{key}"
            query |= {"versionId": args["version_id"]} if "version_id" in args else {}
        if req.op == "PUT":
            data = _bytes(req.connection, args)
            headers = {"Content-Type": args["content_type"]} | {f"x-amz-meta-{name.lower()}": value for name, value in args.get("metadata", {}).items()}
            headers |= {"If-None-Match": "*"} if args.get("create_only") else {}
        method, host = "GET" if req.op == "LIST" else req.op, urlsplit(base).netloc
        headers = sign(method, host, path, query, headers, data, keys, self._region or region(host))
        address = encode(path, "/") + (f"?{canonical_query(query)}" if query else "")
        try:
            connection = self._connect(req._replace(target=base + address), secret, timeout_s)
        except OSError as error:
            return Response("", "none", None, f"{type(error).__name__}: no connection")
        try:
            connection.request(method, address, data or None, headers | ({"Content-Length": str(len(data))} if req.op == "PUT" else {}))
            reply = connection.getresponse()
            limit = MAX_XML if req.op == "LIST" or reply.status >= 300 else self._max
            size = int(reply.getheader("Content-Length") or 0)
            if req.op == "GET" and reply.status < 300 and size > limit:
                return Response("", "none", None, f"the object has {size} bytes. The limit is {limit}: max_bytes in [plugins.s3]")
            raw = reply.read(limit + 1)
        except (OSError, http.client.HTTPException, ValueError) as error:
            return Response("", "unknown" if self.classify(req) == "mutate" else "none", None, f"{type(error).__name__}: no response")
        finally:
            connection.close()
        if reply.status >= 300:
            problem = clean(_problem(raw) or f"HTTP {reply.status}")
            return Response("", "unknown" if reply.status >= 500 or reply.status == 408 else "none", reply.status, problem)
        if len(raw) > limit:
            return Response("", "none", None, f"the answer has more than {limit} bytes")
        if req.op == "LIST":
            try:
                return Response("", "applied", reply.status, _listing(raw))
            except (ElementTree.ParseError, ValueError) as error:
                return Response("", "none", None, clean(f"the answer is not an S3 listing: {error}")[:300])
        return Response("", "applied", reply.status, _object(req, bucket, key, reply, raw))


def _unsafe(key: str, listing: bool) -> str | None:
    """A gateway can decode a key again, or remove ";name=value". Refuse each key that is then a different one."""
    if not key and not listing:
        return "the path needs a key: BUCKET/KEY"
    if len(key.encode(errors="surrogatepass")) > 1024 or re.search(r"[\ud800-\udfff]", key):
        return "a key has at most 1024 bytes of UTF-8"
    plain = key
    for _ in range(3):
        parts = plain.split("/")
        if any(part.partition(";")[0].strip() in (".", "..") for part in parts) or "" in parts[:-1] or "\\" in plain or re.search(r"[\x00-\x1f\x7f]", plain):
            return "the key has a relative or empty segment, a backslash, or a control character"
        plain = unquote(plain)
    if key.endswith("/") and not listing:
        return "the key ends with /. An object needs a name"
    return None


def _bytes(where: str, args: Mapping[str, Any]) -> bytes:
    if "json" in args:
        return json.dumps(args["json"], ensure_ascii=False).encode()
    value = args.get("text", args.get("base64"))
    if not isinstance(value, str):
        raise BlockedRequest(f"{where} text and base64 must be a text")
    try:
        return value.encode() if "text" in args else base64.b64decode(value, validate=True)
    except (binascii.Error, UnicodeEncodeError):
        raise BlockedRequest(f"{where} the content is not valid base64 or not valid text") from None


def region(host: str) -> str:
    """The region of the usual addresses. An S3 server of your own often accepts us-east-1."""
    if match := re.search(r"(?:^|\.)s3(?:\.dualstack)?[.-]([a-z]{2}(?:-[a-z]+)+-\d)\.amazonaws\.com(?:\.cn)?(?::\d+)?$", host):
        return match[1]
    return "auto" if re.search(r"\.r2\.cloudflarestorage\.com$|^storage\.googleapis\.com$", host) else "us-east-1"


def encode(text: str, safe: str = "") -> str:
    """UriEncode of the specification: each byte except A-Z a-z 0-9 - . _ ~ is %XX."""
    return quote(text, safe=f"-._~{safe}")


def canonical_query(query: Mapping[str, str]) -> str:
    return "&".join(f"{name}={value}" for name, value in sorted((encode(name), encode(value)) for name, value in query.items()))


def sign(method: str, host: str, path: str, query: Mapping[str, str], headers: Mapping[str, str], data: bytes, keys: Keys, region: str,
         now: datetime.datetime | None = None) -> dict[str, str]:
    """The headers with an AWS4-HMAC-SHA256 signature of all of them. S3 encodes the path one time and does not normalize it."""
    stamp = (now or datetime.datetime.now(datetime.UTC)).strftime("%Y%m%dT%H%M%SZ")
    payload = hashlib.sha256(data).hexdigest()  # for no body: the digest of zero bytes
    sent = dict(headers) | {"Host": host, "x-amz-content-sha256": payload, "x-amz-date": stamp} | ({"x-amz-security-token": keys.token} if keys.token else {})
    rows = sorted((name.lower(), " ".join(value.split())) for name, value in sent.items())
    names = ";".join(name for name, _ in rows)
    canonical = "\n".join([method, encode(path, "/"), canonical_query(query), *(f"{name}:{value}" for name, value in rows), "", names, payload])
    scope = f"{stamp[:8]}/{region}/s3/aws4_request"
    key = f"AWS4{keys.secret}".encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    signature = hmac.digest(key, text.encode(), "sha256").hex()
    return sent | {"Authorization": f"AWS4-HMAC-SHA256 Credential={keys.access}/{scope},SignedHeaders={names},Signature={signature}"}


def _tree(raw: bytes) -> ElementTree.Element:
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:  # S3 sends none, and entities can grow without a limit
        raise ValueError("the XML has a document type")
    root = ElementTree.fromstring(raw)
    for item in root.iter():
        item.tag = item.tag.rpartition("}")[2]
    return root


def _problem(raw: bytes) -> str:
    """Code and message of an error. The other fields can have the access key and the signed text."""
    try:
        root = _tree(raw)
    except (ElementTree.ParseError, ValueError):
        return ""
    return ": ".join(filter(None, [root.findtext("Code"), root.findtext("Message")]))[:500]


def _listing(raw: bytes) -> Json:
    root = _tree(raw)
    if root.tag != "ListBucketResult":
        raise ValueError(f"it has {root.tag[:80]}")
    plain = unquote_plus if root.findtext("EncodingType") == "url" else str
    objects: list[Json] = [{"key": plain(item.findtext("Key") or ""), "size": int(item.findtext("Size") or 0), "etag": (item.findtext("ETag") or "").strip('"'),
                            "modified": item.findtext("LastModified")} for item in root.findall("Contents")]
    prefixes: list[Json] = [plain(item.findtext("Prefix") or "") for item in root.findall("CommonPrefixes")]
    return {"objects": objects, "prefixes": prefixes, "next": root.findtext("NextContinuationToken")}


def _object(req: Request, bucket: str, key: str, reply: http.client.HTTPResponse, raw: bytes) -> Json:
    found: dict[str, Json] = {"bucket": bucket, "key": key, "etag": (reply.getheader("ETag") or "").strip('"') or None, "version_id": reply.getheader("x-amz-version-id")}
    if req.op == "DELETE":
        return found | {"delete_marker": reply.getheader("x-amz-delete-marker") == "true"}
    if req.op == "PUT":
        return found | {name: req.args[name] for name in ("size", "sha256", "content_type")}
    media = reply.getheader("Content-Type") or "application/octet-stream"
    metadata: dict[str, Json] = {name.lower().removeprefix("x-amz-meta-"): value for name, value in reply.getheaders() if name.lower().startswith("x-amz-meta-")}
    found |= {"content_type": media, "metadata": metadata, "modified": reply.getheader("Last-Modified")}
    if req.op == "HEAD":
        return found | {"size": int(reply.getheader("Content-Length") or 0)}
    found |= {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    if req.args.get("as", "text" if TEXTUAL.match(media) else "base64") == "text":
        try:
            return found | {"text": raw.decode()}
        except UnicodeDecodeError:  # the content type is wrong: give the bytes
            pass
    return found | {"base64": base64.b64encode(raw).decode()}
