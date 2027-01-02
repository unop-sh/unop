"""Mail with the standard library: SMTP to send, IMAP and POP3 to read.

Each class is a connection and also the event sink or the trigger of its protocol, because both get the table [plugins.<name>].
"""

import asyncio
import base64
import contextlib
import email
import email.policy
import imaplib
import os
import poplib
import re
import smtplib
import socket
import ssl
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from email.message import EmailMessage
from email.utils import formatdate
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit

from unop.contracts import BlockedRequest, Dispatch, Json, Request, Response, Risk
from unop.defaults.approval import added_driver
from unop.defaults.secrets import LocalSecretProvider, Redactor

# One address without quotes, comments, or a route: each server reads it in the same way.
ADDRESS = re.compile(r"[A-Za-z0-9_+'=-]+(?:\.[A-Za-z0-9_+'=-]+)*@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*")
CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
FOLDER = re.compile(r'[^\x00-\x1f\x7f-\uffff"\\*%>]+')
MAX_MAIL = 10 * 1024 * 1024
MAX_TEXT = 100_000
MAX_LIST = 1000
SINK_S = 8.0  # the kernel gives a sink 10 s for one event
ALIASES = {"approval.requested": ("call.WAITING_APPROVAL",), "step.failed": ("attempt.FAILED_CLEAN", "attempt.FAILED_DIRTY")}
EVENTS = ("approval.requested", "step.failed", "run.FAILED", "control.kill")


class MailError(Exception):
    """The server refused, or the answer is not usable. Nothing changed. The text has no secret."""


class SendFailed(Exception):
    """The server did not accept a notification. The text has no secret."""


class _Login:
    """The user, the password, and a function that removes them from a text of the server."""

    def __init__(self, url: str, secret: str | None) -> None:
        parts = urlsplit(url)
        self.host, self.port, self.secure = parts.hostname or "", parts.port, parts.scheme.endswith("s")
        self.user, self.password = parts.username or "", secret or ""
        if secret and not self.user:
            self.user, colon, self.password = secret.partition(":")
            if not colon:
                raise MailError("the secret must be user:password, or put the user in base_url")
        if CONTROL.search(self.user + self.password):
            raise MailError("the user or the password has a control character")
        forms = [f"\0{self.user}\0{self.password}", self.password] if self.password else []
        self.clean: Callable[[str], str] = Redactor([secret or "", self.password, *(base64.b64encode(form.encode()).decode() for form in forms)]).redact


class _Mail:
    scheme = ""
    idempotent = False

    def _setup(self, ca_file: str, insecure: bool) -> None:
        self._ca, self._insecure = os.path.expanduser(ca_file), insecure

    def _tls(self) -> ssl.SSLContext:
        try:
            return ssl.create_default_context(cafile=self._ca or None)
        except OSError as error:  # before the connection
            raise MailError(f"ca_file {self._ca} in [plugins.{self.scheme}] is not a readable PEM certificate: {error.strerror or error}") from None

    def _operand(self, raw: Request, ops: Sequence[str], keys: Sequence[str]) -> str:
        if raw.op.upper() not in ops:
            raise BlockedRequest(f"{raw.connection}: the {self.scheme} operations are {', '.join(ops)}")
        if not raw.target.startswith((f"{self.scheme}://", f"{self.scheme}s://")):
            raise BlockedRequest(f"{raw.connection}: base_url must start with {self.scheme}s:// or {self.scheme}:// (STARTTLS)")
        if unknown := set(raw.args) - set(keys):
            raise BlockedRequest(f"{raw.connection}: unknown argument {sorted(unknown)[0]}. {raw.op.upper()} has: {', '.join(keys) or 'none'}")
        return raw.target.partition("://")[2].partition("/")[2]

    async def _send(self, req: Request, secret: str | None, work: Callable[[_Login], Json], changes: bool) -> Response:
        clean: Callable[[str], str] = Redactor([secret or ""]).redact
        try:
            login = _Login(req.target, secret)
            clean = login.clean
            return Response("", "applied", None, await asyncio.to_thread(work, login))
        except MailError as error:
            return Response("", "none", None, clean(str(error))[:2000])
        except ssl.SSLCertVerificationError as error:  # before the login
            return Response("", "none", None, clean(_hint(error, self.scheme))[:2000])
        except (OSError, EOFError, ValueError, smtplib.SMTPException, imaplib.IMAP4.error, poplib.error_proto) as error:
            return Response("", "unknown" if changes else "none", None, clean(f"{type(error).__name__}: {error}")[:2000])


def _hint(error: ssl.SSLCertVerificationError, scheme: str) -> str:
    return f"the certificate of the mail server is not valid: {error.verify_message}. For a private CA, set ca_file in [plugins.{scheme}]"


@contextlib.contextmanager
def _before_change() -> Iterator[None]:
    """An error here has no effect on the server."""
    try:
        yield
    except ssl.SSLCertVerificationError:
        raise
    except (OSError, EOFError, ValueError, smtplib.SMTPException, imaplib.IMAP4.error, poplib.error_proto) as error:
        raise MailError(f"{type(error).__name__}: {error}") from None


class Smtp(_Mail):
    """SEND to one address: smtps://host/person@example.com. The address is the path, thus the policy decides who can get mail."""

    scheme = "smtp"
    operations: Sequence[str] = ("SEND",)

    def __init__(self, *, sender: str = "", url: str = "", to: Sequence[str] = (), events: Sequence[str] = EVENTS, secret_ref: str | None = None,
                 ca_file: str = "", allow_insecure_smtp: bool = False) -> None:
        if isinstance(to, str) or isinstance(events, str):
            raise ValueError("to and events must be lists")
        for address in [*to, *([sender] if sender else [])]:
            if not ADDRESS.fullmatch(address):
                raise ValueError(f"{address!r} is not a plain mail address")
        if url and not re.match(r"smtps?://", url):
            raise ValueError("url must start with smtps:// or smtp://")
        if secret_ref is not None and not secret_ref.startswith(("env://", "file://")):
            raise ValueError("secret_ref must be env://NAME or file:///path")
        self._sender, self._url, self._to, self._events, self._ref = sender, url, list(to), tuple(events), secret_ref
        self._setup(ca_file, allow_insecure_smtp)

    def canonicalize(self, raw: Request) -> Request:
        to = self._operand(raw, self.operations, ("subject", "text", "html"))
        if not ADDRESS.fullmatch(to):
            raise BlockedRequest(f"{raw.connection}: the path must be one plain mail address. Use one request for each person")
        for key, value in raw.args.items():
            if not isinstance(value, str):
                raise BlockedRequest(f"{raw.connection}: {key} must be a text")
            if any("\ud800" <= character <= "\udfff" for character in value):
                raise BlockedRequest(f"{raw.connection}: {key} has half of a character pair (U+D800 to U+DFFF). A mail cannot have it")
        if CONTROL.search(str(raw.args.get("subject", ""))):
            raise BlockedRequest(f"{raw.connection}: the subject has a line break or a control character")
        if not raw.args.get("text") and not raw.args.get("html"):
            raise BlockedRequest(f"{raw.connection}: give text or html")
        name, _, domain = to.rpartition("@")
        return raw._replace(op="SEND", target=f"{raw.target[:-len(to)]}{name}@{domain.lower()}")

    def classify(self, req: Request) -> Risk:
        return "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        args: Mapping[str, Any] = req.args
        to = req.target.partition("://")[2].partition("/")[2]
        return await self._send(req, secret, lambda login: self._deliver(
            login, [to], args.get("subject", ""), args.get("text", ""), args.get("html", ""), external_key, timeout_s), True)

    def _deliver(self, login: _Login, to: Sequence[str], subject: str, text: str, html: str, key: str, timeout_s: float) -> Json:
        sender = self._sender or (login.user if ADDRESS.fullmatch(login.user) else "")
        if not sender:
            raise MailError("set sender in [plugins.smtp]")
        message = EmailMessage(policy=email.policy.SMTP)
        message["From"], message["To"], message["Subject"], message["Date"] = sender, ", ".join(to), subject, formatdate(localtime=False)
        # The same call has the same ID: a person or a server can see a repeated message.
        message["Message-ID"] = f"<{re.sub(r'[^A-Za-z0-9.-]', '-', key)}@{sender.rpartition('@')[2]}>"
        message["Auto-Submitted"] = "auto-generated"
        if text or not html:
            message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html") if text else message.set_content(html, subtype="html")
        with _before_change():
            server = self._open(login, timeout_s)
        try:
            refused = server.send_message(message, sender, list(to))
        except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError) as error:  # the server said no
            raise MailError(f"{type(error).__name__}: {error}") from None
        finally:
            with contextlib.suppress(OSError, smtplib.SMTPException):
                server.quit()
            server.close()
        return {"message_id": str(message["Message-ID"]), "to": [address for address in to if address not in refused]}

    def _open(self, login: _Login, timeout_s: float) -> smtplib.SMTP:
        local_hostname = socket.gethostname() or "localhost"  # getfqdn() can stall for seconds on macOS
        server = smtplib.SMTP_SSL(login.host, login.port or 465, local_hostname=local_hostname, timeout=timeout_s, context=self._tls()) if login.secure \
            else smtplib.SMTP(login.host, login.port or 587, local_hostname=local_hostname, timeout=timeout_s)
        try:
            if not login.secure and not self._insecure:
                server.starttls(context=self._tls())
            if login.user and login.password:
                server.login(login.user, login.password)
        except BaseException:
            server.close()
            raise
        return server

    async def emit(self, seq: int, event_type: str, payload: Mapping[str, Json]) -> None:
        name = next((name for name in self._events if event_type in ALIASES.get(name, ()) or fnmatchcase(event_type, name)), None)
        if name is None:
            return
        if not self._url or not self._to:
            raise SendFailed("set url and to in [plugins.smtp]")
        title = next((alias for alias, types in ALIASES.items() if event_type in types), event_type)
        request: Any = payload.get("request")
        # Only the operation and the target: the arguments can have personal data, and they stay in the journal.
        found = {"Workflow": payload.get("workflow"), "Step": payload.get("step"), "Error": payload.get("error"), "Run": payload.get("run_id"),
                 "Action": f"{request['op']} {request['target']}" if isinstance(request, dict) else None}
        lines = [f"{label}: {str(value)[:1500]}" for label, value in found.items() if value]
        if title == "approval.requested" and payload.get("approval"):
            lines.append(f"To approve: {'' if added_driver(request) else f'unop approve {payload['approval']} && '}unop resume {payload.get('run_id')}")
        secret = LocalSecretProvider().resolve(self._ref, origin=self._url) if self._ref else None
        subject = CONTROL.sub(" ", f"[unop] {title}: {payload.get('workflow')}")[:200]
        response = await self._send(Request("events", "SEND", self._url, {}), secret, lambda login: self._deliver(
            login, self._to, login.clean(subject), login.clean("\n".join(lines)), "", f"{payload.get('run_id')}-{seq}", SINK_S), True)
        if response.effect != "applied":
            raise SendFailed(f"the mail server did not accept the event: {response.body}")


def _summary(raw: bytes) -> tuple[Any, dict[str, Json]]:
    message = email.message_from_bytes(raw, policy=email.policy.default)

    def header(name: str) -> str:
        try:
            return CONTROL.sub(" ", str(message[name] or ""))[:2000]
        except Exception:  # the parser of the standard library fails on some hostile headers
            return ""

    return message, {name.lower().replace("-", "_"): header(name) for name in ("From", "To", "Cc", "Subject", "Date", "Message-ID", "In-Reply-To")}


def _read(raw: bytes) -> dict[str, Json]:
    """The headers, one text body, and the names of the attachments. The content of a mail is not trusted."""
    message, found = _summary(raw)
    text, kind = "", "none"
    try:
        if part := message.get_body(preferencelist=("plain", "html")):
            text, kind = str(part.get_content()), part.get_content_subtype()
        files: list[Json] = [{"name": CONTROL.sub(" ", str(item.get_filename() or "")), "type": item.get_content_type()} for item in message.iter_attachments()]
    except Exception:  # an unknown charset or a broken structure
        text, kind, files = raw.partition(b"\r\n\r\n")[2].decode(errors="replace"), "raw", []
    return found | {"text": text[:MAX_TEXT], "text_type": kind, "truncated": len(text) > MAX_TEXT, "attachments": files}


class _Poll(_Mail):
    """Start one run for each new message. Messages from before the start are not reported. Nothing changes on the server.

    shortcut: the position is in memory. Mail that comes while 'unop listen' is stopped starts no run. Set existing = true, or search in the workflow.
    """

    def _trigger(self, url: str, secret_ref: str | None, interval_s: float, existing: bool) -> None:
        if url and not re.match(rf"{self.scheme}s?://", url):
            raise ValueError(f"url must start with {self.scheme}s:// or {self.scheme}://")
        if not isinstance(interval_s, (int, float)) or not 0.05 <= interval_s <= 86400:
            raise ValueError("interval_s must be between 0.05 and 86400")
        if secret_ref is not None and not secret_ref.startswith(("env://", "file://")):
            raise ValueError("secret_ref must be env://NAME or file:///path")
        self._url, self._ref, self._interval_s, self._existing = url, secret_ref, float(interval_s), existing

    def _new(self, login: _Login, known: Any) -> tuple[Any, list[dict[str, Json]]]:
        """known is None at the first poll. Return the new position and the new messages."""
        raise NotImplementedError

    async def listen(self, dispatch: Dispatch) -> None:
        if not self._url:
            raise ValueError(f"set url in [plugins.{self.scheme}]")
        known = None
        while True:
            login = _Login(self._url, LocalSecretProvider().resolve(self._ref, origin=self._url) if self._ref else None)
            try:
                known, found = await asyncio.to_thread(self._new, login, known)
            except (OSError, EOFError, ValueError, MailError, imaplib.IMAP4.error, poplib.error_proto) as error:
                text = login.clean(f"{type(error).__name__}: {error}")[:500]
                if known is None:  # a wrong address or password must not repeat
                    raise MailError(text) from None
                print(f"{self.scheme}: {text}. The next try is in {self._interval_s:g} s", file=sys.stderr, flush=True)
                found = []
            for item in found:
                await dispatch(item)
            await asyncio.sleep(self._interval_s)


class Imap(_Poll):
    """SEARCH and FETCH read a folder and mark nothing. DELETE marks a message, UNDELETE takes the mark away, EXPUNGE erases, MOVE moves.

    The path is the folder. For MOVE it is SOURCE>TARGET, thus the policy also decides the target.
    """

    scheme = "imap"
    READS = ("SEARCH", "FETCH")
    operations: Sequence[str] = (*READS, "MOVE", "DELETE", "UNDELETE", "EXPUNGE")

    def __init__(self, *, url: str = "", folder: str = "INBOX", query: str = "ALL", secret_ref: str | None = None, interval_s: float = 60,
                 existing: bool = False, ca_file: str = "", allow_insecure_imap: bool = False) -> None:
        if not FOLDER.fullmatch(folder) or CONTROL.search(query) or not query.isascii():
            raise ValueError("folder and query must be ASCII texts without control characters")
        self._folder, self._query = folder, query
        self._trigger(url, secret_ref, interval_s, existing)
        self._setup(ca_file, allow_insecure_imap)

    def canonicalize(self, raw: Request) -> Request:
        op = raw.op.upper()
        path = self._operand(raw, self.operations, ("query", "limit") if op == "SEARCH" else ("uid",))
        folders = path.split(">")
        if len(folders) != (2 if op == "MOVE" else 1) or not all(FOLDER.fullmatch(name) for name in folders):
            raise BlockedRequest(f"{raw.connection}: the path must be {'SOURCE>TARGET' if op == 'MOVE' else 'one folder'}, with ASCII characters only")
        if op == "SEARCH":
            query, limit = raw.args.get("query", "ALL"), raw.args.get("limit", 100)
            if not isinstance(query, str) or not query.strip() or not query.isascii() or CONTROL.search(query):
                raise BlockedRequest(f"{raw.connection}: query must be an ASCII text without control characters, for example UNSEEN FROM \"alerts\"")
            if type(limit) is not int or not 1 <= limit <= MAX_LIST:
                raise BlockedRequest(f"{raw.connection}: limit must be between 1 and {MAX_LIST}")
        elif type(uid := raw.args.get("uid")) is not int or not 0 < uid < 2**32:
            raise BlockedRequest(f"{raw.connection}: uid must be a number from SEARCH")
        return raw._replace(op=op)

    def classify(self, req: Request) -> Risk:
        return "read" if req.op.upper() in self.READS else "mutate"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        path = req.target.partition("://")[2].partition("/")[2]
        return await self._send(req, secret, lambda login: self._do(login, req.op, path.split(">"), req.args, timeout_s), req.op not in self.READS)

    @contextlib.contextmanager
    def _open(self, login: _Login, folder: str, readonly: bool, timeout_s: float) -> Iterator[imaplib.IMAP4]:
        with _before_change():
            server = imaplib.IMAP4_SSL(login.host, login.port or 993, ssl_context=self._tls(), timeout=timeout_s) if login.secure \
                else imaplib.IMAP4(login.host, login.port or 143, timeout=timeout_s)
        try:
            with _before_change():
                if not login.secure and not self._insecure:
                    server.starttls(self._tls())
                if login.password:
                    server.login(login.user, login.password)
                _ok(server.select(f'"{folder}"', readonly))
            yield server
        finally:
            with contextlib.suppress(OSError, imaplib.IMAP4.error):
                server.logout()

    def _do(self, login: _Login, op: str, folders: Sequence[str], args: Mapping[str, Any], timeout_s: float) -> Json:
        with self._open(login, folders[0], op in self.READS, timeout_s) as server:
            if op == "SEARCH":
                found = _uids(server, str(args.get("query", "ALL")))
                newest: list[Json] = [*sorted(found, reverse=True)[:args.get("limit", 100)]]
                return {"uids": newest, "total": len(found)}
            uid = str(args["uid"])
            with _before_change():  # a UID command for an absent message gives OK
                if int(uid) not in _uids(server, f"UID {uid}"):
                    raise MailError(f"the folder has no message {uid}")
            if op == "FETCH":
                return {"uid": int(uid)} | _read(_body(server, uid))
            if op in ("DELETE", "UNDELETE"):
                _ok(server.uid("STORE", uid, "+FLAGS" if op == "DELETE" else "-FLAGS", r"(\Deleted)"))
                return {"uid": int(uid)}
            need = "MOVE" if op == "MOVE" else "UIDPLUS"
            if need not in server.capabilities:  # EXPUNGE without a uid would also erase the messages that other programs marked
                raise MailError(f"the server has no {need}")
            if op == "MOVE":
                _ok(server.uid("MOVE", uid, f'"{folders[1]}"'))
                code = server.response("COPYUID")[1][-1]
                new = code.split()[-1].decode() if code else ""
                return {"uid": int(uid), "folder": folders[1], "new_uid": int(new) if new.isdigit() else None}
            with _before_change():
                if int(uid) not in _uids(server, f"UID {uid} DELETED"):
                    raise MailError(f"message {uid} is not marked. Use DELETE first")
            _ok(server.uid("EXPUNGE", uid))
            return {"uid": int(uid)}

    def _new(self, login: _Login, known: Any) -> tuple[Any, list[dict[str, Json]]]:
        with self._open(login, self._folder, True, 30) as server:
            epoch = server.response("UIDVALIDITY")[1][-1]  # a new value: the server numbered the folder again
            first = known is None or known[0] != epoch
            last = 0 if first else known[1]
            found = sorted(uid for uid in _uids(server, f"UID {last + 1}:* {self._query}") if uid > last)  # n:* always has the newest message
            report: list[int] = [] if first and not (known is None and self._existing) else found
            items: list[dict[str, Json]] = [{**_summary(_body(server, str(uid), "HEADER"))[1], "folder": self._folder, "uid": uid} for uid in report]
            return (epoch, max([last, *found])), items


def _ok(answer: tuple[str, Any]) -> Any:
    kind, data = answer
    if kind != "OK":
        raise MailError(f"the server said {kind}: {(data or [b''])[0]!r}")
    return data


def _uids(server: imaplib.IMAP4, query: str) -> list[int]:
    return [int(word) for part in _ok(server.uid("SEARCH", query)) if part for word in part.split()]


def _body(server: imaplib.IMAP4, uid: str, part: str = "") -> bytes:
    if not part:
        size = re.search(rb"RFC822\.SIZE (\d+)", b" ".join(item for item in _ok(server.uid("FETCH", uid, "(RFC822.SIZE)")) if isinstance(item, bytes)))
        if size is None or int(size[1]) > MAX_MAIL:
            raise MailError(f"the message has more than {MAX_MAIL} bytes, or no size")
    data = _ok(server.uid("FETCH", uid, f"(BODY.PEEK[{part}])"))  # PEEK: the message stays unread
    return next((bytes(item[1]) for item in data if isinstance(item, tuple)), b"")


class Pop3(_Poll):
    """LIST and RETR read. DELE erases. The path is the unique ID of a message, and it is empty for LIST."""

    scheme = "pop3"
    operations: Sequence[str] = ("LIST", "RETR", "DELE")

    def __init__(self, *, url: str = "", secret_ref: str | None = None, interval_s: float = 60, existing: bool = False, ca_file: str = "",
                 allow_insecure_pop3: bool = False) -> None:
        self._trigger(url, secret_ref, interval_s, existing)
        self._setup(ca_file, allow_insecure_pop3)

    def canonicalize(self, raw: Request) -> Request:
        uid, op = self._operand(raw, self.operations, ()), raw.op.upper()
        if (op == "LIST") is bool(uid) or not re.fullmatch(r"[\x21-\x7e]{0,70}", uid):
            raise BlockedRequest(f"{raw.connection}: the path must be {'empty' if op == 'LIST' else 'the uid of a message from LIST'}")
        return raw._replace(op=op)

    def classify(self, req: Request) -> Risk:
        return "mutate" if req.op.upper() == "DELE" else "read"

    async def send(self, req: Request, secret: str | None, external_key: str, timeout_s: float) -> Response:
        uid = req.target.partition("://")[2].partition("/")[2]
        return await self._send(req, secret, lambda login: self._do(login, req.op, uid, timeout_s), req.op == "DELE")

    @contextlib.contextmanager
    def _open(self, login: _Login, timeout_s: float) -> Iterator[poplib.POP3]:
        with _before_change():
            server = poplib.POP3_SSL(login.host, login.port or 995, timeout=timeout_s, context=self._tls()) if login.secure \
                else poplib.POP3(login.host, login.port or 110, timeout=timeout_s)
        try:
            with _before_change():
                if not login.secure and not self._insecure:
                    server.stls(context=self._tls())
                if login.password:
                    server.user(login.user)
                    server.pass_(login.password)
            yield server
        finally:
            with contextlib.suppress(OSError):
                server.close()  # without QUIT the server erases nothing

    def _do(self, login: _Login, op: str, uid: str, timeout_s: float) -> Json:
        with self._open(login, timeout_s) as server:
            with _before_change():
                numbers = _numbers(server)
                if op == "LIST":
                    sizes = {number: int(size) for number, size in (line.decode().split()[:2] for line in server.list()[1])}
                    rows: list[Json] = [{"uid": name, "size": sizes.get(number)} for name, number in numbers.items()]
                    return {"messages": rows[-MAX_LIST:], "total": len(rows)}
                if uid not in numbers:
                    raise MailError(f"the mailbox has no message {uid}")
                if op == "RETR":
                    if int(server.list(int(numbers[uid])).split()[2]) > MAX_MAIL:  # type: ignore[attr-defined]
                        raise MailError(f"the message has more than {MAX_MAIL} bytes")
                    return {"uid": uid} | _read(b"\r\n".join(server.retr(int(numbers[uid]))[1]))
                server.dele(int(numbers[uid]))
            server.quit()  # the server erases the message now
            return {"uid": uid}

    def _new(self, login: _Login, known: Any) -> tuple[Any, list[dict[str, Json]]]:
        with self._open(login, 30) as server:
            numbers = _numbers(server)
            report = [uid for uid in numbers if uid not in known] if known is not None else list(numbers) if self._existing else []
            return set(numbers), [{**_summary(b"\r\n".join(server.top(int(numbers[uid]), 0)[1]))[1], "uid": uid} for uid in report]


def _numbers(server: poplib.POP3) -> dict[str, str]:
    """The number of a message is valid for one session only. Its unique ID stays."""
    return {uid: number for number, uid in (line.decode().split()[:2] for line in server.uidl()[1])}
