"""The mail plugin with real local servers and TLS."""

import asyncio
import importlib.util
import json
import os
import ssl
import subprocess
import sys
from collections.abc import Callable, Iterator
from email import message_from_bytes, policy
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from unop.contracts import BlockedRequest, Request, Response
from unop.policy import Layer, accepted_layer, decide
from unop_mail import Imap, MailError, Pop3, SendFailed, Smtp

spec = importlib.util.spec_from_file_location("mail_servers", Path(__file__).with_name("servers.py"))
assert spec and spec.loader
servers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(servers)

SECRET = "ops:pass-word-1"
HANDLERS = {"smtp": servers.SmtpHandler, "imap": servers.ImapHandler, "pop3": servers.Pop3Handler}
DRIVERS: dict[str, Any] = {"smtp": Smtp, "imap": Imap, "pop3": Pop3}


@pytest.fixture(scope="module")
def cert(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("cert")
    (folder / "cnf").write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\n[dn]\n[v3]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n"
                                "keyUsage=critical,digitalSignature,keyCertSign\nsubjectKeyIdentifier=hash\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "key", "-out", "pem", "-subj", "/CN=test", "-days", "2", "-config", "cnf"],
                   cwd=folder, check=True, capture_output=True)
    return folder / "pem"


@pytest.fixture
def start(cert: Path) -> Iterator[Callable[..., Any]]:
    made: list[Any] = []

    def make(kind: str, implicit: bool = True, **options: Any) -> Any:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, cert.with_name("key"))
        made.append(servers.Mail(HANDLERS[kind], tls, implicit, **options))
        made[-1].base = f"{kind}{'s' if implicit else ''}://127.0.0.1:{made[-1].port}"
        return made[-1]

    yield make
    for server in made:
        server.shutdown()
        server.server_close()


def do(driver: Any, server: Any, op: str, path: str = "", secret: str | None = SECRET, **args: Any) -> Response:
    request = driver.canonicalize(Request("mail", op, f"{server.base}/{path}", args))
    result: Response = asyncio.run(driver.send(request, secret, "run-1/call:2", 5))
    assert "pass-word-1" not in str(result) and "wrong-pw" not in str(result)
    return result


def smtp(cert: Path, **options: Any) -> Smtp:
    return Smtp(sender="unop@example.com", ca_file=str(cert), **options)


@pytest.mark.parametrize("implicit", [True, False])
@pytest.mark.parametrize("kind, op, path, args", [("smtp", "SEND", "ops@example.com", {"text": "x"}), ("imap", "SEARCH", "INBOX", {}), ("pop3", "LIST", "", {})])
def test_tls_is_necessary(start: Any, cert: Path, kind: str, op: str, path: str, args: Any, implicit: bool) -> None:
    server = start(kind, implicit)
    extra = {"sender": "unop@example.com"} if kind == "smtp" else {}
    assert do(DRIVERS[kind](ca_file=str(cert), **extra), server, op, path, **args).effect == "applied"
    secret_lines = [line for line in server.commands if "AUTH" in line or "LOGIN" in line or "PASS" in line]
    assert secret_lines and all(line.startswith("tls ") for line in secret_lines)
    # The certificate is not from a CA of this computer.
    server.commands.clear()
    result = do(DRIVERS[kind](**extra), server, op, path, **args)
    assert result.effect == "none" and f"set ca_file in [plugins.{kind}]" in str(result.body) and not any(word in str(server.commands) for word in ("AUTH", "LOGIN", "PASS"))


@pytest.mark.parametrize("kind, op, path, args", [("smtp", "SEND", "ops@example.com", {"text": "x"}), ("imap", "SEARCH", "INBOX", {}), ("pop3", "LIST", "", {})])
def test_a_server_without_starttls_gets_nothing_except_if_the_operator_permits_it(start: Any, kind: str, op: str, path: str, args: Any) -> None:
    server = start(kind, False, no_starttls=True)
    extra = {"sender": "unop@example.com"} if kind == "smtp" else {}
    assert do(DRIVERS[kind](**extra), server, op, path, **args).effect == "none"
    assert not server.sent and not any(word in str(server.commands) for word in ("AUTH", "LOGIN", "PASS", "MAIL"))
    key = f"allow_insecure_{kind}"
    assert do(DRIVERS[kind](**extra, **{key: True}), server, op, path, **args).effect == "applied"
    # The key counts only in an operator file, not in a manifest that a person accepted.
    layer = accepted_layer([], {"plugins": {kind: {key: True, "ca_file": "x"}}})
    assert layer.data["plugins"] == {kind: {"ca_file": "x"}}


def test_send(start: Any, cert: Path) -> None:
    server = start("smtp")
    result = do(smtp(cert), server, "send", "Ops@EXAMPLE.com", subject="Dïsk", text="Hello\n.\nEnd", html="<b>x</b>")
    assert result.effect == "applied" and result.body == {"message_id": "<run-1-call-2@example.com>", "to": ["Ops@example.com"]}
    message = message_from_bytes(server.sent[0], policy=policy.default)
    assert message["Subject"] == "Dïsk" and message["From"] == "unop@example.com" and message["To"] == "Ops@example.com"
    body = message.get_body(("plain",))  # type: ignore[attr-defined]
    assert body.get_content().split() == ["Hello", "..", "End"]  # the client doubled the dot of the line
    assert do(smtp(cert), server, "SEND", "nobody@example.com", text="x").effect == "none"
    wrong = do(smtp(cert), server, "SEND", "a@example.com", secret="ops:wrong-pw", text="x")  # the server repeats the password, also in base64
    import base64
    assert wrong.effect == "none" and "535" in str(wrong.body) and base64.b64encode(b"\0ops\0wrong-pw").decode() not in str(wrong.body)
    assert do(smtp(cert), start("smtp", lost=True), "SEND", "a@example.com", text="x").effect == "unknown"
    assert do(Smtp(ca_file=str(cert)), server, "SEND", "a@example.com", text="x").effect == "none"  # no sender


@pytest.mark.parametrize("path, args", [
    ("a@example.com,b@evil.com", {"text": "x"}), ("a@example.com b@evil.com", {"text": "x"}), ("<a@evil.com>@example.com", {"text": "x"}),
    ("a%evil.com@example.com", {"text": "x"}), ('"b@evil.com"@example.com', {"text": "x"}), ("@evil.com:a@example.com", {"text": "x"}), ("", {"text": "x"}),
    ("a@example.com\r\nRCPT TO:<b@evil.com>", {"text": "x"}), ("a@example.com", {"text": "x", "subject": "a\r\nBcc: b@evil.com"}),
    ("a@example.com", {"text": "x", "subject": "a\nb"}), ("a@example.com", {"text": "x", "subject": "a\rb"}), ("a@example.com", {"text": "x", "subject": "a\u2028b"}),
    ("a@example.com", {"text": "x", "bcc": "b@evil.com"}), ("a@example.com", {"text": ["x"]}), ("a@example.com", {"subject": "x"})])
def test_header_injection_and_hidden_recipients_are_refused(path: str, args: Any) -> None:
    with pytest.raises(BlockedRequest):
        Smtp(sender="unop@example.com").canonicalize(Request("mail", "SEND", f"smtps://mail.example.com/{path}", args))


def test_the_policy_selects_the_recipients() -> None:
    rule = {"type": "smtp", "base_url": "smtps://mail.example.com", "methods": ["SEND"], "paths": ["*@example.com", "boss@partner.org"]}
    layers = [Layer("operator", {"connections": {"mail": rule}})]
    driver = Smtp(sender="unop@example.com")

    def gate(path: str) -> str:
        request = driver.canonicalize(Request("mail", "SEND", f"smtps://mail.example.com/{path}", {"text": "x"}))
        return decide(layers, request, driver.classify(request)).gate

    assert [gate(path) for path in ("a@example.com", "a@EXAMPLE.com", "boss@partner.org")] == ["ask"] * 3
    assert [gate(path) for path in ("a@evil.com", "a@example.com.evil.com", "x@partner.org", "a@sub.example.com")] == ["deny"] * 4


def test_reads_and_changes() -> None:
    for driver, reads, changes in ((Smtp(), "", "SEND"), (Imap(), "SEARCH FETCH", "MOVE DELETE UNDELETE EXPUNGE"), (Pop3(), "LIST RETR", "DELE")):
        assert [driver.classify(Request("m", op, "x", {})) for op in reads.split()] == ["read"] * len(reads.split())
        assert [driver.classify(Request("m", op, "x", {})) for op in changes.split()] == ["mutate"] * len(changes.split())
        assert not driver.idempotent


def test_imap(start: Any, cert: Path) -> None:
    server, driver = start("imap"), Imap(ca_file=str(cert))
    assert do(driver, server, "SEARCH", "INBOX", query='UNSEEN FROM "bob"', limit=1).body == {"uids": [7], "total": 2}
    assert do(driver, server, "FETCH", "INBOX", uid=4).body == {
        "uid": 4, "from": "Bob <bob@example.com>", "to": "ops@example.com", "cc": "", "subject": "Disk full ä", "date": "", "message_id": "<1@example.com>",
        "in_reply_to": "", "text": "The disk is full.\r\n", "text_type": "plain", "truncated": False, "attachments": []}
    second: Any = do(driver, server, "FETCH", "INBOX", uid=7).body
    assert second["text"].strip() == "see file" and second["attachments"] == [{"name": "a.pdf", "type": "application/pdf"}]
    text = str(server.commands)
    assert "EXAMINE" in text and "SELECT" not in text and "BODY.PEEK[]" in text  # a read marks nothing
    assert do(driver, server, "EXPUNGE", "INBOX", uid=4).effect == "none" and 4 in server.mails  # not marked
    assert do(driver, server, "DELETE", "INBOX", uid=4).effect == "applied" and server.flags == {4}
    assert do(driver, server, "UNDELETE", "INBOX", uid=4).effect == "applied" and not server.flags
    assert do(driver, server, "DELETE", "INBOX", uid=99).effect == "none"
    do(driver, server, "DELETE", "INBOX", uid=4)
    assert do(driver, server, "EXPUNGE", "INBOX", uid=4).effect == "applied" and list(server.mails) == [7]
    assert do(driver, server, "MOVE", "INBOX>Done", uid=7).body == {"uid": 7, "folder": "Done", "new_uid": 31} and not server.mails
    assert do(driver, server, "SEARCH", "Absent").effect == "none"
    assert do(driver, server, "SEARCH", "INBOX", secret="ops:wrong-pw").effect == "none"
    old = start("imap", basic=True)
    old.flags.add(4)
    assert do(driver, old, "EXPUNGE", "INBOX", uid=4).effect == do(driver, old, "MOVE", "INBOX>Done", uid=4).effect == "none" and len(old.mails) == 2
    assert do(driver, start("imap", size=99_999_999), "FETCH", "INBOX", uid=4).effect == "none"


@pytest.mark.parametrize("op, path, args", [
    ("SEARCH", "INBOX", {"query": "ALL\r\nA1 DELETE INBOX"}), ("SEARCH", 'IN"BOX', {}), ("SEARCH", "A>B", {}), ("SEARCH", "", {}), ("SEARCH", "INBOX", {"limit": 0}),
    ("SEARCH", "INBOX", {"limit": True}), ("FETCH", "INBOX", {"uid": "1:*"}), ("FETCH", "INBOX", {}), ("DELETE", "INBOX", {"uid": 0}), ("MOVE", "INBOX", {"uid": 1}),
    ("MOVE", "A>B>C", {"uid": 1}), ("MOVE", "A>B", {"uid": 1, "to": "C"}), ("CREATE", "X", {}), ("SEARCH", "INBOX", {"query": "é"})])
def test_wrong_imap_requests_are_refused(op: str, path: str, args: Any) -> None:
    with pytest.raises(BlockedRequest):
        Imap().canonicalize(Request("mail", op, f"imaps://mail.example.com/{path}", args))


def test_pop3(start: Any, cert: Path) -> None:
    server, driver = start("pop3"), Pop3(ca_file=str(cert))
    listed: Any = do(driver, server, "LIST").body
    assert [row["uid"] for row in listed["messages"]] == ["id-4", "id-7"] and listed["total"] == 2
    found: Any = do(driver, server, "RETR", "id-4").body
    assert found["subject"] == "Disk full ä" and found["text"].strip() == "The disk is full." and len(server.mails) == 2
    assert do(driver, server, "RETR", "id-5").effect == do(driver, server, "DELE", "id-5").effect == "none"
    assert do(driver, server, "DELE", "id-4").effect == "applied" and list(server.mails) == [7]  # the correct one, not number 4
    lost = start("pop3", lost=True)
    assert do(driver, lost, "DELE", "id-4").effect == "unknown"
    for op, path, args in (("LIST", "x", {}), ("RETR", "", {}), ("DELE", "a b", {}), ("RETR", "id-4", {"x": 1}), ("TOP", "id-4", {})):
        with pytest.raises(BlockedRequest):
            driver.canonicalize(Request("mail", op, f"pop3s://h/{path}", args))


def listen(trigger: Any, change: Callable[[], None], count: int) -> list[Any]:
    async def run() -> list[Any]:
        found: list[Any] = []

        async def dispatch(payload: Any) -> Any:
            found.append(payload)
            return {}

        task = asyncio.create_task(trigger.listen(dispatch))
        await asyncio.sleep(0.4)
        change()
        for _ in range(100):
            if len(found) >= count or task.done():
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return found
    return asyncio.run(run())


@pytest.mark.parametrize("kind", ["imap", "pop3"])
def test_the_triggers_report_new_mail_one_time(start: Any, cert: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL", SECRET)
    server = start(kind)
    options = {"url": server.base, "secret_ref": "env://MAIL", "interval_s": 0.05, "ca_file": str(cert)}
    found = listen(DRIVERS[kind](**options), lambda: server.mails.update({12: b"From: x@example.com\r\nSubject: new\r\n\r\nbody\r\n"}), 1)
    assert [(item["subject"], item["uid"]) for item in found] == [("new", 12 if kind == "imap" else "id-12")]
    assert not any(word in str(server.commands) for word in ("SELECT", "STORE", "DELE "))
    assert len(listen(DRIVERS[kind](**options, existing=True), lambda: None, 3)) == 3
    if kind == "imap":
        def renumber() -> None:
            server.epoch = 10
        assert listen(Imap(**options), renumber, 1) == []


@pytest.mark.parametrize("kind", ["imap", "pop3"])
def test_a_trigger_with_a_wrong_password_stops(start: Any, cert: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL", "ops:wrong-pw")
    server = start(kind)
    trigger = DRIVERS[kind](url=server.base, secret_ref="env://MAIL", interval_s=0.05, ca_file=str(cert))
    with pytest.raises(MailError) as caught:
        asyncio.run(asyncio.wait_for(trigger.listen(None), 5))
    assert "wrong-pw" not in str(caught.value) and caught.value.__cause__ is None


def test_the_event_sink(start: Any, cert: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL", SECRET)
    server = start("smtp")
    sink = smtp(cert, url=server.base, to=["oncall@example.com", "boss@example.com"], secret_ref="env://MAIL")
    payload = {"run_id": "r1", "workflow": "deploy\r\nBcc: evil@evil.com", "step": "s", "approval": "ap-1", "error": "used pass-word-1 here",
               "request": {"op": "POST", "target": "https://api.example.com/x", "args": {"json": "personal data"}}}
    asyncio.run(sink.emit(3, "call.WAITING_APPROVAL", payload))
    asyncio.run(sink.emit(4, "run.RUNNING", payload))  # not selected
    question = {"connection": "ctx.approve", "op": "APPROVE", "target": "create", "args": {"reason": "Continue?", "driver": "fido2"}}
    asyncio.run(sink.emit(5, "call.WAITING_APPROVAL", payload | {"request": question}))
    raw, added = server.sent
    assert b"unop approve" not in added and b"unop resume r1" in added  # only the added driver can grant
    message = message_from_bytes(raw, policy=policy.default)
    assert message["Bcc"] is None and message["Subject"].startswith("[unop] approval.requested: deploy") and message["Message-ID"] == "<r1-3@example.com>"
    text = message.get_content()  # type: ignore[attr-defined]
    assert "unop approve ap-1 && unop resume r1" in text and "POST https://api.example.com/x" in text and "personal data" not in text
    assert b"pass-word-1" not in raw and sum("RCPT" in line.upper() for line in server.commands) == 4
    with pytest.raises(SendFailed):
        asyncio.run(Smtp(sender="a@example.com", url="smtps://127.0.0.1:1", to=["a@example.com"]).emit(1, "run.FAILED", {}))


@pytest.mark.parametrize("make", [lambda: Smtp(sender="a\nb@example.com"), lambda: Smtp(to="a@example.com"), lambda: Smtp(url="http://x"), lambda: Smtp(secret_ref="hunter2"),
                                  lambda: Imap(url="smtp://x"), lambda: Imap(interval_s=0), lambda: Imap(query="a\r\nb"), lambda: Imap(secret_ref="x"), lambda: Pop3(url="x")])
def test_wrong_settings_stop_the_start(make: Callable[[], Any]) -> None:
    with pytest.raises(ValueError):
        make()


FLOW = '''# /// script
# requires-python = ">=3.12"
# dependencies = ["unop", "unop-mail"]
# [tool.unop]
# name = "mail"
# [tool.unop.connections.mail]
# type = "smtp"
# base_url = "BASE"
# methods = ["SEND"]
# paths = ["*@example.com"]
# secret_ref = "env://MAIL"
# ///
from unop import Workflow

wf = Workflow()


@wf.step("tell")
async def tell(ctx) -> str:
    reply = await ctx.request("mail", "SEND", ctx.vars["to"], subject="Hi", text="Hello", irreversible=True)
    return reply.body["message_id"]
'''


def test_a_workflow_sends_after_an_approval(start: Any, cert: Path, tmp_path: Path) -> None:
    server = start("smtp")
    config = tmp_path / "home/.config/unop"
    config.mkdir(parents=True)
    (config / "policy.toml").write_text(f'[connections.mail]\ntype = "smtp"\nbase_url = "{server.base}"\nmethods = ["SEND"]\npaths = ["*@example.com"]\n'
                                        f'secret_ref = "env://MAIL"\n[plugins.smtp]\nsender = "unop@example.com"\nca_file = "{cert}"\n')
    (tmp_path / "mail.py").write_text(FLOW.replace("BASE", server.base))
    env = {"HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"], "MAIL": SECRET, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}

    def unop(*words: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "unop.cli", *words], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

    first = unop("run", "mail.py", "--json", "--var", "to=a@example.com")
    assert first.returncode == 75 and not server.sent, first.stderr
    run = json.loads(first.stdout)["run_id"]
    approval = next(json.loads(line)["approval"] for line in unop("logs", run, "--jsonl").stdout.splitlines() if json.loads(line).get("approval"))
    assert unop("approve", approval).returncode == 0
    done = unop("resume", run, "--json")
    assert done.returncode == 0 and len(server.sent) == 1, done.stdout + done.stderr
    refused = unop("run", "mail.py", "--json", "--var", "to=a@evil.com")
    assert refused.returncode not in (0, 75) and "not permitted" in refused.stdout + refused.stderr and len(server.sent) == 1
    assert not any(b"pass-word-1" in file.read_bytes() for file in (tmp_path / ".runtime").rglob("*") if file.is_file())


def test_the_entry_points() -> None:
    found = {point.name for point in entry_points(group="unop.plugins") if point.value.startswith("unop_mail:")}
    assert found == {"connection:smtp", "events:smtp", "connection:imap", "trigger:imap", "connection:pop3", "trigger:pop3"}


@pytest.mark.parametrize("key", ["subject", "text", "html"])
def test_half_of_a_character_pair_is_refused_before_the_connection(key: str) -> None:
    with pytest.raises(BlockedRequest, match=key):
        Smtp(sender="unop@example.com").canonicalize(Request("mail", "SEND", "smtps://mail.example.com/a@example.com", {"text": "x", key: "a\ud800"}))


@pytest.mark.parametrize("content", [None, "not a certificate"])
def test_a_wrong_ca_file_is_named_and_sends_nothing(start: Any, tmp_path: Path, content: str | None) -> None:
    server, file = start("smtp"), tmp_path / "ca.pem"
    if content:
        file.write_text(content)
    try:
        shown = do(Smtp(ca_file=str(file), sender="unop@example.com"), server, "SEND", "a@example.com", text="x")
        assert shown.effect == "none"
    except BlockedRequest as error:
        shown = error  # type: ignore[assignment]
    assert "ca_file" in str(shown) and not server.sent
