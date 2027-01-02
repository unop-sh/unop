"""Small mail servers for the tests. They keep the received commands."""

import base64
import re
import socketserver
import ssl
import threading
from typing import Any

MAILS = {4: b"From: Bob <bob@example.com>\r\nTo: ops@example.com\r\nSubject: =?utf-8?q?Disk_full_=C3=A4?=\r\nMessage-ID: <1@example.com>\r\n\r\nThe disk is full.\r\n",
         7: b"From: eve@example.com\r\nSubject: hi\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\nContent-Type: text/plain\r\n\r\nsee file\r\n"
            b"--b\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=a.pdf\r\n\r\nxx\r\n--b--\r\n"}


class Mail(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, kind: type[socketserver.StreamRequestHandler], tls: ssl.SSLContext, implicit: bool, **options: Any) -> None:
        super().__init__(("127.0.0.1", 0), kind)
        self.tls, self.implicit, self.options = tls, implicit, options
        self.commands: list[str] = []
        self.sent: list[bytes] = []
        self.mails, self.flags, self.epoch = dict(MAILS), set[int](), 9
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass


class Handler(socketserver.StreamRequestHandler):
    server: Mail

    def setup(self) -> None:
        self.secure = False
        super().setup()
        if self.server.implicit:
            self.upgrade()

    def upgrade(self) -> None:
        self.request = self.connection = self.server.tls.wrap_socket(self.connection, server_side=True)
        super().setup()
        self.secure = True

    def say(self, text: str | bytes) -> None:
        self.wfile.write((text.encode() if isinstance(text, str) else text) + b"\r\n")

    def line(self) -> str:
        raw = self.rfile.readline()
        if not raw:
            raise EOFError
        text = raw.decode().rstrip("\r\n")
        self.server.commands.append(("tls " if self.secure else "plain ") + text)
        return text


class SmtpHandler(Handler):
    def handle(self) -> None:
        self.say("220 test")
        while True:
            line = self.line()
            word = line.split(" ")[0].upper()
            if word == "EHLO":
                offer = [] if self.secure or self.server.options.get("no_starttls") else ["STARTTLS"]
                for item in ["250-test", *(f"250-{name}" for name in offer), "250 AUTH PLAIN"]:
                    self.say(item)
            elif word == "STARTTLS":
                self.say("220 go")
                self.upgrade()
            elif word == "AUTH":
                good = base64.b64decode(line.split()[2]) == b"\0ops\0pass-word-1"
                self.say("235 ok" if good else f"535 wrong: {line} {base64.b64decode(line.split()[2])!r}")  # a server that repeats the secret
            elif word == "RCPT":
                self.say("550 no such person" if "nobody@" in line else "250 ok")
            elif word == "DATA":
                self.say("354 go")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    data += self.rfile.readline()
                self.server.sent.append(data)
                if self.server.options.get("lost"):
                    return
                self.say("250 ok")
            elif word == "QUIT":
                self.say("221 bye")
                return
            else:
                self.say("250 ok")


class ImapHandler(Handler):
    def handle(self) -> None:
        server = self.server
        self.say("* OK test")
        while True:
            tag, command, *rest = self.line().split(" ", 2)
            word, text = command.upper(), rest[0] if rest else ""
            if word == "CAPABILITY":
                extra = "" if self.secure or server.options.get("no_starttls") else " STARTTLS"
                self.say(f"* CAPABILITY IMAP4rev1{'' if server.options.get('basic') else ' MOVE UIDPLUS'}{extra}")
            elif word == "STARTTLS":
                self.say(f"{tag} OK go")
                self.upgrade()
                continue
            elif word == "LOGIN":
                if text != 'ops "pass-word-1"':
                    self.say(f"{tag} NO wrong login {text}")
                    continue
            elif word in ("SELECT", "EXAMINE"):
                if "Absent" in text:
                    self.say(f"{tag} NO no such folder")
                    continue
                self.say(f"* {len(server.mails)} EXISTS")
                self.say(f"* OK [UIDVALIDITY {server.epoch}] ok")
            elif word == "UID":
                self.uid(text)
            elif word == "LOGOUT":
                self.say("* BYE")
                self.say(f"{tag} OK bye")
                return
            self.say(f"{tag} OK done")

    def uid(self, text: str) -> None:
        server = self.server
        word, _, rest = text.partition(" ")
        if word == "SEARCH":
            found = set(server.mails)
            if match := re.match(r"UID (\d+)(:\*)?", rest):
                first = int(match[1])
                found = {uid for uid in found if uid == first or match[2] and (uid > first or uid == max(found))}
            if "DELETED" in rest:
                found &= server.flags
            self.say("* SEARCH " + " ".join(map(str, sorted(found))))
            return
        uid = int(rest.split()[0])
        if word == "FETCH" and "SIZE" in rest:
            self.say(f"* 1 FETCH (UID {uid} RFC822.SIZE {server.options.get('size') or len(server.mails[uid])})")
        elif word == "FETCH":
            body = server.mails[uid]
            self.say(f"* 1 FETCH (UID {uid} BODY[] {{{len(body)}}}".encode() + b"\r\n" + body + b")")
        elif word == "STORE":
            (server.flags.add if "+FLAGS" in rest else server.flags.discard)(uid)
        elif word == "EXPUNGE":
            del server.mails[uid]
        elif word == "MOVE":
            del server.mails[uid]
            self.say(f"* OK [COPYUID 3 {uid} 31] moved")


class Pop3Handler(Handler):
    def handle(self) -> None:
        server, gone = self.server, set[int]()
        ids = sorted(server.mails)
        self.say("+OK test")
        while True:
            word, *rest = self.line().split(" ")
            number = int(rest[0]) if rest and rest[0].isdigit() else 0
            if word == "CAPA":
                self.many([] if self.secure or server.options.get("no_starttls") else ["STLS"])
            elif word == "STLS":
                self.say("+OK go")
                self.upgrade()
            elif word == "PASS":
                self.say("+OK" if rest == ["pass-word-1"] else f"-ERR wrong {rest}")
            elif word == "UIDL":
                self.many([f"{index} id-{uid}" for index, uid in enumerate(ids, 1)])
            elif word == "LIST" and number:
                self.say(f"+OK {number} {len(server.mails[ids[number - 1]])}")
            elif word == "LIST":
                self.many([f"{index} {len(server.mails[uid])}" for index, uid in enumerate(ids, 1)])
            elif word in ("RETR", "TOP"):
                self.say("+OK")
                self.wfile.write(server.mails[ids[number - 1]] + b".\r\n")
            elif word == "DELE":
                gone.add(ids[number - 1])
                self.say("+OK")
            elif word == "QUIT":
                if server.options.get("lost"):
                    return
                for uid in gone:
                    del server.mails[uid]
                self.say("+OK bye")
                return
            else:
                self.say("+OK")

    def many(self, lines: list[str]) -> None:
        for line in ["+OK", *lines, "."]:
            self.say(line)
