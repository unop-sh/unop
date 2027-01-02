"""Sessions that end at once: the file, and the addresses of a real daemon and a real hub."""

import http.client
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from unop_access import Access
from unop_access import sessions as module
from unop_access.sessions import Sessions

USERS = {"alice": "approver", "bob": "operator", "carol": "admin", "vera": "viewer"}
SERVERS = pytest.mark.parametrize("name", ["daemon", "hub"])


def mint(store: Sessions, user: str = "alice", **more: Any) -> tuple[str, Any]:
    return store.mint(user, ("approver",), **{"label": "laptop", "kind": "remote_cli", "seconds": 60, "basis": "b", **more})


def test_a_session_lives_until_its_end_or_its_revocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Sessions(tmp_path / "s.db")
    token, session = mint(store)
    found = store.find(token, "remote_cli")
    assert found == session and session.session_id.startswith("sess-") and session.roles == ("approver",)
    assert store.find(token, "browser") is store.find(token + "x", "remote_cli") is store.find("", "remote_cli") is store.find("\udc80", "remote_cli") is None
    assert store.revoke("carol", session_id=session.session_id) == 1 and store.find(token, "remote_cli") is None
    assert store.revoke("carol", session_id=session.session_id) == 0  # the first one stays in the record
    ended = store.get(session.session_id)
    assert ended and ended.revoked_by == "carol" and ended.revoked_at
    old, late = mint(store)
    now = time.time()
    monkeypatch.setattr(module.time, "time", lambda: now + 61)
    assert store.find(old, "remote_cli") is None and store.revoke("carol") == 0
    monkeypatch.setattr(module.time, "time", lambda: now + 31 * 86400)
    mint(store)
    assert store.get(late.session_id) is None  # an old row goes away. The audit stays
    assert [row[1:4] for row in store.audit()][:3] == [("alice", "mint", session.session_id), ("carol", "revoke", session.session_id), ("alice", "mint", late.session_id)]


def test_a_session_ends_with_the_one_that_made_it(tmp_path: Path) -> None:
    store = Sessions(tmp_path / "s.db")
    _, browser = mint(store, kind="browser", seconds=60)
    token, child = mint(store, parent=browser, seconds=9999)
    assert child.expires_at == browser.expires_at
    assert store.revoke("alice", session_id=browser.session_id) == 2 and store.find(token, "remote_cli") is None
    with pytest.raises(LookupError):
        mint(store, parent=browser)


def test_the_file_has_no_token(tmp_path: Path) -> None:
    store = Sessions(tmp_path / "s.db")
    tokens = [mint(store)[0] for _ in range(3)]
    store.revoke("alice")
    for file in tmp_path.iterdir():
        assert file.stat().st_mode & 0o777 == 0o600 and not any(token.encode() in file.read_bytes() for token in tokens), file
    with sqlite3.connect(tmp_path / "s.db") as other:
        assert other.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    (tmp_path / "s.db").chmod(0o644)
    with pytest.raises(PermissionError):
        Sessions(tmp_path / "s.db")


def test_many_requests_and_a_revocation_at_the_same_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two servers with one file. No 'database is locked', and no request passes after the revocation came back."""
    monkeypatch.setattr(module, "SEEN_S", -1)  # each read also writes
    stores = [Sessions(tmp_path / "s.db") for _ in range(2)]
    tokens = [mint(stores[index % 2], user=f"u{index % 4}")[0] for index in range(8)]
    errors: list[BaseException] = []
    late: list[str] = []
    done, stop = threading.Event(), threading.Event()

    def work(index: int) -> None:
        try:
            while not stop.is_set():
                over = done.is_set()  # before the read
                if stores[index % 2].find(tokens[index], "remote_cli") and over:
                    late.append(tokens[index])
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=work, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)
    for index in range(20):
        mint(stores[index % 2], user="other")
    assert stores[0].revoke("admin") == 28
    done.set()
    time.sleep(0.3)
    stop.set()
    for thread in threads:
        thread.join()
    assert not errors and not late


def test_a_changed_credential_is_not_the_same_user(monkeypatch: pytest.MonkeyPatch) -> None:
    def access(token: str, role: str) -> Access:
        monkeypatch.setenv("ANN", token * 40)
        return Access("t" * 40, {"ann": {"token_ref": "env://ANN", "role": role}}, "test")

    first = access("a", "admin").recall("ann", ("admin",))
    assert first and first[1] != "a" * 40 and first == access("a", "admin").recall("ann", ("admin",))
    second = access("b", "admin").recall("ann", ("admin",))
    assert second and second[1] != first[1]
    assert access("a", "viewer").recall("ann", ("admin",)) is access("a", "admin").recall("bob", ("admin",)) is None
    assert access("a", "admin").recall("oidc:ann", ("admin",)) is access("a", "admin").recall("proxy:ann", ("admin",)) is None


# The real servers.


class Box:
    def __init__(self, tmp: Path, name: str, users: bool = True) -> None:
        self.config, self.root, self.name = tmp / "home/.config/unop", tmp / "work", name
        self.config.mkdir(parents=True)
        self.root.mkdir()
        self.tokens = {user: f"token-of-{user}-" + "0123456789" * 3 for user in USERS}
        table = "".join(f'[users.{user}]\ntoken_ref = "env://{user.upper()}"\nrole = "{role}"\n' for user, role in USERS.items())
        self.file = self.config / f"{name}.toml"
        self.file.write_text(table if users else "")
        self.env = {"HOME": str(tmp / "home"), "PATH": os.environ["PATH"], "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
                    **{user.upper(): value for user, value in self.tokens.items()}}
        self.output = ""

    def start(self, *hidden: str) -> None:
        """hidden: IDs of plugins that this server does not find."""
        target = "unop_daemon.server" if self.name == "daemon" else "unop_hub.server"
        code = f"import sys, unop.plugins as p\nfound = p.discover\np.discover = lambda: {{k: v for k, v in found().items() if k not in {hidden!r}}}\nfrom {target} import main\nsys.exit(main(['--port', '0']))"
        self.process = subprocess.Popen([sys.executable, "-c", code], env=self.env, cwd=self.root, text=True, stderr=subprocess.PIPE)
        assert self.process.stderr
        line = self.process.stderr.readline()
        assert "http://127.0.0.1:" in line, line + self.process.stderr.read()
        self.port = int(line.rsplit(":", 1)[1].split("/")[0])
        self.tokens["admin"] = (self.config / f"{self.name}.token").read_text().strip()

    def stop(self) -> None:
        self.process.send_signal(signal.SIGTERM)
        self.output += self.process.communicate(timeout=20)[1]

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def send(self, method: str, path: str, token: str = "", body: Any = None, **headers: str) -> tuple[int, Any, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        connection.request(method, path, None if body is None else json.dumps(body).encode(), ({"Authorization": f"Bearer {token}"} if token else {}) | headers)
        reply = connection.getresponse()
        data = reply.read()
        connection.close()
        return reply.status, json.loads(data) if reply.headers["Content-Type"] == "application/json" else data, reply.headers

    def lease(self, user: str, label: str = "laptop", **more: Any) -> tuple[str, str]:
        status, value, _ = self.send("POST", "/api/sessions", self.tokens[user], {"label": label, **more})
        assert status == 201, value
        return value["token"], value["session_id"]

    def browser(self, user: str, **headers: str) -> dict[str, str]:
        status, _, reply = self.send("POST", "/login", body={"token": self.tokens[user]}, Origin=self.origin, **headers)
        assert status == 200 and "HttpOnly" in reply["Set-Cookie"]
        return {"Cookie": reply["Set-Cookie"].split(";")[0]}

    def works(self, token: str = "", **headers: str) -> bool:
        status = self.send("GET", "/api/runs", token, **headers)[0]
        assert status in (200, 401)
        return status == 200


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Callable[..., Box]]:
    made: list[Box] = []

    def make(name: str, users: bool = True, hidden: tuple[str, ...] = (), more: str = "") -> Box:
        made.append(Box(tmp_path, name, users))
        made[-1].file.write_text(more + made[-1].file.read_text())
        made[-1].start(*hidden)
        return made[-1]

    yield make
    for item in made:
        if item.process.poll() is None:
            item.stop()


@SERVERS
def test_the_owner_ends_the_own_session(box: Any, name: str) -> None:
    server = box(name)
    token, id_ = server.lease("alice", "Ann's laptop")
    assert server.works(token)
    [row] = server.send("GET", "/api/sessions", token)[1]
    assert (row["user"], row["roles"], row["label"], row["kind"], row["current"]) == ("alice", ["approver"], "Ann's laptop", "remote_cli", True)
    assert 28700 < row["expires_at"] - row["issued_at"] <= 28800 and "token" not in row and "token_sha256" not in row
    assert server.send("DELETE", f"/api/sessions/{id_}", token)[:2] == (200, {"revoked": 1})
    assert not server.works(token) and server.send("DELETE", f"/api/sessions/{id_}", token)[0] == 401
    assert server.works(server.tokens["alice"])  # her own token is a different thing


@SERVERS
def test_an_admin_ends_one_all_of_a_user_and_all(box: Any, name: str) -> None:
    server = box(name)
    admin = server.tokens["admin"]
    alice, bob = [server.lease("alice", f"a{index}") for index in range(3)], server.lease("bob")
    page = server.browser("alice")
    assert server.send("DELETE", f"/api/sessions/{alice[0][1]}", admin)[1] == {"revoked": 1}
    assert [server.works(token) for token, _ in alice] == [False, True, True] and server.works(**page)
    assert server.send("POST", "/api/sessions/revoke-user/alice", admin, {})[1] == {"revoked": 3}
    assert not any(server.works(token) for token, _ in alice) and not server.works(**page) and server.works(bob[0])
    assert server.send("POST", "/api/sessions/revoke-user/nobody", admin, {})[1] == {"revoked": 0}
    carol, boss = server.lease("carol"), server.browser("admin")
    assert len(server.send("GET", "/api/sessions", carol[0])[1]) == 7  # those that ended are in the list too
    assert server.send("POST", "/api/sessions/revoke-all", carol[0], {})[1] == {"revoked": 3}
    assert not server.works(bob[0]) and not server.works(carol[0]) and not server.works(**boss)
    assert server.works(admin) and server.works(server.lease("bob")[0])  # the owner keeps the control, and a person can come back
    assert server.send("DELETE", "/api/sessions/sess-0", admin)[0] == 404


@SERVERS
def test_a_user_has_no_right_to_the_sessions_of_others(box: Any, name: str) -> None:
    server = box(name)
    _, id_ = server.lease("alice")
    for user in ("bob", "vera"):
        for token in (server.tokens[user], server.lease(user)[0]):
            assert {row["user"] for row in server.send("GET", "/api/sessions", token)[1]} == {user}
            for method, path in (("DELETE", id_), ("DELETE", "sess-unknown"), ("POST", "revoke-user/alice"), ("POST", f"revoke-user/{user}"), ("POST", "revoke-all")):
                assert server.send(method, f"/api/sessions/{path}", token, {})[0] == 403, (user, path)
            assert server.send("DELETE", "/api/runs/x", token)[0] in (403, 404)
    assert server.send("GET", "/api/sessions")[0] == server.send("POST", "/api/sessions", body={"label": "x"})[0] == 401
    assert server.send("GET", "/api/sessions", server.tokens["admin"])[1][-1]["revoked_at"] is None


@SERVERS
def test_a_copy_of_the_cookie_is_dead_after_the_sign_out(box: Any, name: str) -> None:
    server = box(name)
    agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    stolen, other = server.browser("alice", **{"User-Agent": agent}), server.browser("alice")
    [last, first] = server.send("GET", "/api/sessions", **stolen)[1]
    assert (first["label"], first["kind"], first["current"], last["label"]) == ("Safari on macOS", "browser", True, "Browser")
    for origin in ({}, {"Origin": "https://evil.example"}):  # each change with a cookie needs the Origin of the page
        for method, path in (("DELETE", f"/api/sessions/{first['session_id']}"), ("POST", "/api/sessions"), ("POST", "/api/sessions/revoke-all"), ("POST", "/logout")):
            assert server.send(method, path, body={"label": "x"}, **stolen, **origin)[0] == 403
    assert server.works(**stolen)
    value = stolen["Cookie"].split("=", 1)[1]
    assert not server.works(value)  # a cookie is no bearer token: that would go around the Origin
    token, _ = server.lease("bob")
    assert not server.works(Cookie=stolen["Cookie"].split("=")[0] + "=" + token) and server.send("POST", "/login", body={"token": token}, Origin=server.origin)[0] == 401
    status, lease, _ = server.send("POST", "/api/sessions", body={"label": "made by the page"}, **stolen, Origin=server.origin)
    assert status == 201 and server.works(lease["token"])
    assert server.send("POST", "/logout", body={}, **stolen, Origin=server.origin)[0] == 200
    assert not server.works(**stolen) and not server.works(lease["token"]) and server.works(**other)


@SERVERS
def test_a_lease_makes_no_lease_and_has_an_end(box: Any, name: str) -> None:
    server = box(name, more="session_max_s = 7200\n")
    token, id_ = server.lease("alice", ttl_s=60)
    assert server.send("POST", "/api/sessions", token, {"label": "more"})[0] == 403
    for body in ({}, {"label": ""}, {"label": "a\nb"}, {"label": "\u202eab"}, {"label": "x" * 65}, {"label": 1}, {"label": "x", "ttl_s": 59}, {"label": "x", "ttl_s": 7201},
                 {"label": "x", "ttl_s": True}, {"label": "x", "ttl_s": "60"}):
        assert server.send("POST", "/api/sessions", server.tokens["alice"], body)[0] == 400, body
    row = next(row for row in server.send("GET", "/api/sessions", server.tokens["admin"])[1] if row["session_id"] == id_)
    assert round(row["expires_at"] - row["issued_at"]) == 60
    default = server.send("POST", "/api/sessions", server.tokens["alice"], {"label": "x"})[1]
    assert round(default["expires_at"] - default["issued_at"]) == 7200  # not longer than the operator permits
    with sqlite3.connect(server.config / f"{name}_sessions.db", timeout=10) as db:
        db.execute("UPDATE sessions SET expires_at = ? WHERE session_id = ?", (time.time() - 1, id_))
    assert not server.works(token)


@SERVERS
def test_a_restart_and_a_changed_user(box: Any, name: str) -> None:
    server = box(name)
    alice, bob, page = server.lease("alice")[0], server.lease("bob")[0], server.browser("vera")
    ended, id_ = server.lease("alice")
    server.send("DELETE", f"/api/sessions/{id_}", ended)
    server.stop()
    server.file.write_text(server.file.read_text().replace('role = "operator"', 'role = "viewer"'))
    old = server.port
    server.start()
    page = {"Cookie": page["Cookie"].replace(str(old), str(server.port))}
    assert server.works(alice) and server.works(**page) and not server.works(ended)  # a revocation stays
    assert not server.works(bob)  # his role is a different one now
    server.stop()
    server.file.write_text(server.file.read_text().replace("[users.alice]", "[users.anna]"))
    server.start()
    assert not server.works(alice)
    server.stop()
    (server.config / f"{name}.token").write_text("n" * 40)
    server.start()
    assert not server.works(Cookie=page["Cookie"])  # a new token of the server ends all


@SERVERS
def test_the_audit_and_the_output_have_no_token(box: Any, name: str) -> None:
    server = box(name)
    token, id_ = server.lease("alice")
    page = server.browser("bob")
    server.send("POST", "/api/sessions/revoke-user/alice", server.tokens["carol"], {})
    listing = json.dumps(server.send("GET", "/api/sessions", server.tokens["admin"])[1])
    server.stop()
    store = Sessions(server.config / f"{name}_sessions.db")
    rows = store.audit()
    assert [(who, action, user) for _, who, action, _, user, _ in rows] == [("alice", "mint", "alice"), ("bob", "mint", "bob"), ("carol", "revoke", "alice")]
    assert rows[2][3] == id_ and abs(rows[2][0] - time.time()) < 60
    store.close()
    for secret in (token, page["Cookie"].split("=", 1)[1]):
        assert secret not in server.output + listing + json.dumps(rows)
        assert not any(secret.encode() in file.read_bytes() for file in server.config.iterdir())


@SERVERS
def test_a_server_without_users(box: Any, name: str) -> None:
    server = box(name, users=False)
    token, _ = server.lease("admin")
    page = server.browser("admin")
    assert server.works(token) and server.works(**page)
    assert "user" not in server.send("GET", "/api/ui", **page)[1] and server.send("GET", "/api/ui", **page)[1]["sessions"] is True
    assert server.send("POST", "/api/sessions/revoke-all", server.tokens["admin"], {})[1] == {"revoked": 2}
    assert not server.works(token) and not server.works(**page) and server.works(server.tokens["admin"])


@SERVERS
@pytest.mark.parametrize("users", [True, False])
def test_a_server_without_the_plugin(box: Any, name: str, users: bool) -> None:
    server = box(name, users, hidden=("access:sessions",))
    page = server.browser("admin")
    assert server.works(**page) and server.send("GET", "/api/ui", **page)[1]["sessions"] is False
    status, value, _ = server.send("POST", "/api/sessions", server.tokens["admin"], {"label": "x"})
    assert status == 404 and "unop-access" in value["error"]
    assert server.send("POST", "/logout", body={}, Origin=server.origin)[0] == 200 and server.works(**page)  # a stranger signs out nobody
    assert server.send("POST", "/logout", body={}, **page, Origin=server.origin)[0] == 200
    assert server.works(**page) is users  # with [users], a sign-out needs the list. Without, each browser is out
    assert server.works(**server.browser("admin"))


def test_an_open_event_stream_ends_with_its_session(box: Any) -> None:
    server = box("daemon")
    token, id_ = server.lease("alice")
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    connection.request("GET", "/api/events", headers={"Authorization": f"Bearer {token}"})
    reply = connection.getresponse()
    assert reply.status == 200 and reply.readline() == b": connected\n"
    server.send("DELETE", f"/api/sessions/{id_}", server.tokens["admin"])
    start = time.monotonic()
    reply.read()  # to the end of the stream
    connection.close()
    assert time.monotonic() - start < 3


@SERVERS
def test_a_file_that_others_can_read_stops_the_start(box: Any, name: str) -> None:
    server = box(name)
    server.stop()
    (server.config / f"{name}_sessions.db").chmod(0o644)
    with pytest.raises(AssertionError, match="chmod 600"):
        server.start()
