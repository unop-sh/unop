"""connection:model-api: the endpoints of an OpenAI-compatible server, one request for one answer.

The path ends with the name of the endpoint, for example v1/embeddings. The arguments of the request are the JSON body.
"""

import asyncio
import base64
import binascii
import http.client
import json
import math
import re
import secrets
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Json, Request, Response, Risk
from unop.defaults.http import AMBIGUOUS, HttpDriver
from unop.policy import split

MAX_BYTES = 32 * 1024 * 1024
FILE = {"base64", "name", "content_type"}
NEEDS = {"chat/completions": ("messages",), "decisions": ("input", "questions"), "embeddings": ("input",), "rerank": ("query", "documents"), "responses": ("input",), "images/generations": ("prompt",),
         "audio/transcriptions": ("file",), "audio/speech": ("input", "voice")}


class ModelApiDriver(HttpDriver):
    """The table [plugins.model-api]. secret_header: the header for the key without a change. Default: Authorization, as a Bearer token."""

    idempotent = False
    operations = ("POST",)

    def __init__(self, *, secret_header: str | None = None, max_bytes: int = MAX_BYTES, allow_private_network: bool = False, allow_insecure_http: bool = False) -> None:
        if max_bytes < 1 or (secret_header and not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", secret_header)):
            raise ValueError("max_bytes must be more than 0, and secret_header the name of a header")
        super().__init__(secret_header=secret_header, allow_private_network=allow_private_network, allow_insecure_http=allow_insecure_http)
        self._max = max_bytes

    def canonicalize(self, raw: Request) -> Request:
        where = f"{raw.connection}:"
        if raw.op.upper() != "POST":
            raise BlockedRequest(f"{where} the only operation is POST")
        try:
            base, path = split(raw.target)
        except ValueError as error:
            raise BlockedRequest(f"{where} {error}") from None
        if not base.startswith(("https://", "http://")) or "@" in base or not re.fullmatch(r"[A-Za-z0-9._~/-]+", path) or "//" in path:
            raise BlockedRequest(f"{where} base_url must be https://HOST, and the path plain text such as v1/embeddings")
        name, args = endpoint(path), raw.args
        if name is None:
            raise BlockedRequest(f"{where} the path must end with one of: {', '.join(NEEDS)}")
        if not isinstance(args.get("model"), str) or not args["model"] or any(key not in args for key in NEEDS[name]):
            raise BlockedRequest(f"{where} {name} needs {', '.join(('model', *NEEDS[name]))}")
        if args.get("stream") or args.get("background"):
            raise BlockedRequest(f"{where} stream and background are not possible: one request has one answer")
        if name == "audio/transcriptions":
            _file(where, args["file"])
            if wrong := [key for key, value in args.items() if key != "file" and (not re.fullmatch(r"\w+(?:\[\])?", key, re.A) or not isinstance(value, (str, int, float, list)))]:
                raise BlockedRequest(f"{where} the field {wrong[0][:80]!r} must be a text, a number, or a list")
        if name == "decisions" and (problem := _questions(args["questions"])):
            raise BlockedRequest(f"{where} {problem}")
        return raw._replace(op="POST", target=f"{base}/{path}")

    def classify(self, req: Request) -> Risk:
        """An answer of a model changes nothing. But the server itself runs a hosted tool, such as a remote MCP server."""
        tools = req.args.get("tools") or []
        return "read" if isinstance(tools, list) and all(isinstance(tool, dict) and tool.get("type") == "function" for tool in tools) else "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        return await asyncio.to_thread(self._exchange, req, secret, timeout_s)

    def _exchange(self, req: Request, secret: str | None, timeout_s: float) -> Response:
        name = endpoint(urlsplit(req.target).path)
        args: Any = req.args
        body, media = _form(args) if name == "audio/transcriptions" else (json.dumps(args).encode(), "application/json")
        if len(body) > self._max:
            raise BlockedRequest(f"{req.connection}: the request has {len(body)} bytes. The limit is {self._max}: max_bytes in [plugins.model-api]")
        headers = {"Content-Type": media, "Accept": "*/*"}
        if secret:
            headers |= {self._header: secret} if self._header else {"Authorization": secret if " " in secret else f"Bearer {secret}"}
        try:
            connection = self._connect(req, secret, timeout_s)
        except OSError as error:
            return Response("", "none", None, f"{type(error).__name__}: no connection")
        try:
            connection.request("POST", urlsplit(req.target).path, body, headers)
            reply = connection.getresponse()
            raw = reply.read(self._max + 1)
        except (OSError, http.client.HTTPException) as error:
            return Response("", "unknown", None, f"{type(error).__name__}: no response")
        finally:
            connection.close()
        if reply.status >= 300:
            text = raw[:2000].decode(errors="replace")
            return Response("", "none" if reply.status < 500 and reply.status not in AMBIGUOUS else "unknown", reply.status, text)
        if len(raw) > self._max:
            return Response("", "unknown", None, f"the answer has more than {self._max} bytes")
        kind = (reply.getheader("Content-Type") or "").partition(";")[0].strip().lower()
        if name == "audio/speech":
            if not raw or not kind.startswith(("audio/", "application/octet-stream")):
                return Response("", "unknown", None, f"the answer is not audio: {kind or 'no content type'}")
            return Response("", "applied", reply.status, {"content_type": kind, "size": len(raw), "base64": base64.b64encode(raw).decode()})
        if name == "audio/transcriptions" and args.get("response_format") in ("text", "srt", "vtt"):
            return Response("", "applied", reply.status, {"text": raw.decode(errors="replace").strip()})
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("it is not an object")
            check = CHECKS.get(name or "")
            return Response("", "applied", reply.status, check(args, value) if check else value)
        except (ValueError, TypeError, KeyError, RecursionError) as error:  # without a status: a read with a status counts as answered
            return Response("", "unknown", None, f"the answer of {name} is not usable: {type(error).__name__}: {str(error)[:300]}")


def endpoint(path: str) -> str | None:
    return next((name for name in NEEDS if f"/{path}".endswith(f"/{name}")), None)


def _file(where: str, file: Any) -> bytes:
    try:
        if not isinstance(file, dict) or not {"base64", "name"} <= file.keys() <= FILE or not re.fullmatch(r"[^\x00-\x1f\x7f\"\\/]{1,200}", file["name"]):
            raise ValueError
        if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", file.get("content_type", "application/octet-stream"), re.A):
            raise ValueError
        return base64.b64decode(file["base64"], validate=True)
    except (ValueError, TypeError, binascii.Error):
        raise BlockedRequest(f"{where} file must have base64 and name, and can have content_type") from None


def _form(args: Mapping[str, Any]) -> tuple[bytes, str]:
    """multipart/form-data with one file."""
    mark, file = secrets.token_hex(16), args["file"]
    head = f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="{file["name"]}"\r\nContent-Type: {file.get("content_type", "application/octet-stream")}\r\n\r\n'
    fields = [(key, item) for key, value in args.items() if key != "file" for item in (value if isinstance(value, list) else [value])]
    rest = "".join(f'\r\n--{mark}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{str(item).lower() if isinstance(item, bool) else item}' for key, item in fields)
    return head.encode() + _file("", file) + f"{rest}\r\n--{mark}--\r\n".encode(), f"multipart/form-data; boundary={mark}"


def _questions(questions: Any) -> str | None:
    if not isinstance(questions, list) or not questions or not all(isinstance(item, dict) and item.get("instructions") for item in questions):
        return "questions must be a list of objects with type and instructions"
    for item in questions:
        if item.get("type") not in ("predicate", "choice", "score"):
            return "the type of a question is predicate, choice, or score"
        for kind, key, field in (("choice", "choices", "value"), ("score", "levels", "label")):
            if item["type"] == kind and not (isinstance(rows := item.get(key), list) and len(rows) > 1 and all(isinstance(row, dict) and field in row for row in rows)):
                return f"a {kind} question needs {key}: two or more objects with {field}"
    return None


def _share(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -1e-6 <= value <= 1 + 1e-6:
        raise ValueError("a probability is not between 0 and 1")
    return float(value)


def _decisions(args: Mapping[str, Any], answer: dict[str, Any]) -> Json:
    """A workflow routes on these values: one answer for each question, of its type, with a choice that the question has."""
    answers, questions = answer["answers"], args["questions"]
    if len(answers) != len(questions):
        raise ValueError(f"{len(questions)} questions have {len(answers)} answers")
    for question, item in zip(questions, answers):
        if item["type"] == "refusal":
            continue
        if item["type"] != question["type"] or (question.get("name") is not None and item.get("name") != question["name"]):
            raise ValueError("an answer does not belong to its question")
        if item["type"] == "predicate":
            _share(item["probability"])
            continue
        _share(item["confidence"])
        for row in item["probabilities"]:
            _share(row["probability"])
        if item["type"] == "choice" and not any(type(row["value"]) is type(item["choice"]) and row["value"] == item["choice"] for row in question["choices"]):
            raise ValueError("the choice is not one of the choices")
        if item["type"] == "score" and not 0 <= item["score"] <= len(question["levels"]) - 1 + 1e-6:
            raise ValueError("the score is outside the levels")
    return answer


def _embeddings(args: Mapping[str, Any], answer: dict[str, Any]) -> Json:
    """In the order of the input. A vector with NaN or a different length makes a search wrong without an error."""
    rows = sorted(answer["data"], key=lambda row: row["index"])
    given = args["input"]
    count = len(given) if isinstance(given, list) and given and isinstance(given[0], (str, list, dict)) else 1
    if [row["index"] for row in rows] != list(range(count)):
        raise ValueError(f"{count} inputs have {len(rows)} vectors")
    if args.get("encoding_format") != "base64":
        if len({len(row["embedding"]) for row in rows}) != 1 or not rows[0]["embedding"]:
            raise ValueError("the vectors have different lengths, or no numbers")
        if not all(isinstance(number, (int, float)) and math.isfinite(number) for row in rows for number in row["embedding"]):
            raise ValueError("a vector has a value that is not a number")
        if "dimensions" in args and len(rows[0]["embedding"]) != args["dimensions"]:
            raise ValueError(f"the vectors have {len(rows[0]['embedding'])} dimensions, not {args['dimensions']}")
    return answer | {"data": rows}


def _rerank(args: Mapping[str, Any], answer: dict[str, Any]) -> Json:
    """The best document first."""
    rows = answer["results"]
    places = [row["index"] for row in rows]
    if len(set(places)) != len(places) or not all(type(place) is int and 0 <= place < len(args["documents"]) for place in places):
        raise ValueError("a result does not name one of the documents")
    if not all(math.isfinite(row["relevance_score"]) for row in rows):
        raise ValueError("a score is not a number")
    return answer | {"results": sorted(rows, key=lambda row: -row["relevance_score"])}


CHECKS: Mapping[str, Callable[[Mapping[str, Any], dict[str, Any]], Json]] = {"decisions": _decisions, "embeddings": _embeddings, "rerank": _rerank}
