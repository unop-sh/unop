"""unop-remote: use a daemon or a hub on a different computer. The laptop keeps a lease that ends, not the token of the user."""

import argparse
import contextlib
import getpass
import http.client
import json
import os
import re
import ssl
import sys
import time
import tomllib
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from unop.defaults.secrets import LocalSecretProvider
from unop_ui import tls

from .config import directory

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
ENDED = {"SUCCEEDED", "FAILED", "ROLLED_BACK", "ROLLBACK_FAILED"}
UNITS = {"m": 60, "h": 3600, "d": 86400}
MAX_REPLY = 16 * 1024 * 1024
TIMEOUT_S = 60
POLL_S = 1.0
HIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ud800-\udfff]")


class RemoteError(Exception):
    """The text for the person. It has no token."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def text(value: Any) -> str:
    """The server is not trusted: its text cannot control the terminal."""
    return HIDDEN.sub(lambda found: f"\\u{ord(found[0]):04x}", "-" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def seconds(value: str) -> int:
    found = re.fullmatch(r"(\d{1,6})([mhd])", value, re.A)
    if not found:
        raise argparse.ArgumentTypeError("use a number with m, h, or d, for example 8h")
    return int(found[1]) * UNITS[found[2]]


def profile_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value, re.A):
        raise argparse.ArgumentTypeError("use lowercase letters, digits, - and _")
    return value


def address(url: str, allow_http: bool) -> str:
    """The origin of the server. A token must not go through a network without TLS."""
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        raise RemoteError("the address is not valid") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.path.strip("/") or parts.query or parts.fragment:
        raise RemoteError("the address must have the form https://unop.example.com")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK and not allow_http:
        raise RemoteError("http:// sends your token in clear text through the network. Use https://, or an SSH tunnel to 127.0.0.1."
                          " Only in a network that you trust fully: --allow-http")
    return f"{parts.scheme}://{parts.netloc}"


# The file remotes.toml.


def _path() -> Path:
    return directory() / "remotes.toml"


def load() -> dict[str, dict[str, Any]]:
    path = _path()
    try:
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise RemoteError(f"other users can read {path}. Use chmod 600")
        remotes = tomllib.loads(path.read_text(encoding="utf-8")).get("remotes", {})
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RemoteError(f"{path}: {error}") from None
    if not isinstance(remotes, dict) or not all(isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ("url", "token", "session_id")) for item in remotes.values()):
        raise RemoteError(f"{path} is not valid. Delete it, and connect again")
    return remotes


def save(remotes: dict[str, dict[str, Any]]) -> None:
    """Replace the file in one step. It is for the owner only from its first byte."""
    path, new = _path(), _path().with_suffix(f".{os.getpid()}.new")
    lines = ["# unop-remote writes this file. It has the leases of this computer.\n"]
    for name, table in remotes.items():
        # A JSON text is also a TOML text, if no character is escaped as a surrogate pair. DEL is the one character that only TOML refuses.
        lines.append(f"[remotes.{name}]\n" + "".join(f"{key} = {json.dumps(value, ensure_ascii=False).replace(chr(127), chr(92) + 'u007f')}\n" for key, value in table.items()))
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            file.write("\n".join(lines))
        os.replace(new, path)
    except OSError as error:
        with contextlib.suppress(OSError):
            new.unlink()
        raise RemoteError(f"{path}: {error}") from None


# The server.


class Remote:
    def __init__(self, name: str, table: dict[str, Any]) -> None:
        self.name, self.table = name, table
        self.url = address(table["url"], table.get("allow_http") is True)  # also for a file that a person changed

    def call(self, method: str, path: str, body: Any = None) -> Any:
        """One request. It follows no redirect: the token goes to this server only."""
        parts = urlsplit(self.url)
        assert parts.hostname
        try:
            connection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=TIMEOUT_S, context=tls.client(
                *(str(self.table.get(key, "")) for key in ("tls_ca", "tls_cert", "tls_key")))) if parts.scheme == "https" else http.client.HTTPConnection(parts.hostname, parts.port, timeout=TIMEOUT_S)
        except tls.TlsError as error:
            raise RemoteError(str(error)) from None
        try:
            connection.request(method, path, None if body is None else json.dumps(body).encode(),
                               {"Authorization": f"Bearer {self.table['token']}", "Content-Type": "application/json"})
            reply = connection.getresponse()
            data = reply.read(MAX_REPLY + 1)
        except ssl.SSLCertVerificationError as error:
            raise RemoteError(f"the certificate of {self.url} is not valid: {error.verify_message}. For a private CA, use --tls-ca") from None
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise RemoteError(f"{self.url} gives no answer: {type(error).__name__}") from None
        finally:
            connection.close()
        try:
            value = json.loads(data) if len(data) <= MAX_REPLY else None
        except (ValueError, RecursionError):
            value = None
        if reply.status >= 300 or value is None:
            reason = text(value.get("error")) if isinstance(value, dict) and value.get("error") else f"status {reply.status}"
            raise RemoteError(f"{self.url}: {reason}", reply.status)
        return value

    def rows(self, path: str) -> list[dict[str, Any]]:
        value = self.call("GET", path)
        if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
            raise RemoteError(f"{self.url}: the answer has a wrong form")
        return value

    def place(self, kind: str, key: str, value: str) -> str:
        """The address of the workspace. A hub knows the server of each run and each approval."""
        if self.table.get("hub") is not True:
            space = self.table.get("workspace")
            return f"/api/workspaces/{quote(space, safe='')}" if space else "/api"
        for row in self.rows(f"/api/{kind}"):
            if row.get(key) == value:
                return f"/api/nodes/{quote(str(row.get('node')), safe='')}/workspaces/{quote(str(row.get('workspace')), safe='')}"
        raise RemoteError(f"no server of this hub shows {text(value)}")


def _when(value: Any) -> str:
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, TypeError, ValueError):
        return "-"


def _table(rows: Sequence[Sequence[str]]) -> None:
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


# The commands.


def _credential(ref: str | None) -> str:
    """The token of the user. It is never an argument: other users of this computer can see the arguments."""
    if ref:
        try:
            return LocalSecretProvider().resolve(ref, origin="unop-remote://connect").strip()
        except (LookupError, OSError, ValueError):
            raise RemoteError(f"{ref} is not available. Use env://NAME or file:///path") from None
    value = (getpass.getpass("Your token of this server (it does not show): ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not value:
        raise RemoteError("a token is necessary")
    return value


def connect(args: argparse.Namespace) -> int:
    if (os.name == "posix") and args.tls_key and Path(args.tls_key).expanduser().stat().st_mode & 0o077:
        raise RemoteError(f"other users can read {args.tls_key}. Use chmod 600")
    remotes, name = load(), args.profile or args.remote
    table: dict[str, Any] = {"url": address(args.url, args.allow_http)}
    table |= {key: str(Path(value).expanduser().resolve()) for key in ("tls_ca", "tls_cert", "tls_key") if (value := getattr(args, key))}
    table |= {"allow_http": True} if args.allow_http else {}
    table |= {"workspace": args.workspace} if args.workspace else {}
    own = Remote(name, table | {"token": _credential(args.token_ref)})
    lease = own.call("POST", "/api/sessions", {"label": args.label, **({"ttl_s": args.ttl} if args.ttl else {})})
    if not isinstance(lease, dict) or not re.fullmatch(r"[!-~]{20,200}", str(lease.get("token"))) or not re.fullmatch(r"[\w-]{1,80}", str(lease.get("session_id")), re.A) \
            or not isinstance(lease.get("expires_at"), float):
        raise RemoteError(f"{own.url}: the answer has a wrong form")
    try:
        own.call("GET", "/api/nodes")
        table["hub"] = True
    except RemoteError:  # a daemon has no such address
        pass
    before = remotes.get(name)
    try:
        save(remotes | {name: table | {"label": args.label, "session_id": lease["session_id"], "token": lease["token"], "expires_at": lease["expires_at"]}})
    except RemoteError:
        own.call("DELETE", f"/api/sessions/{quote(lease['session_id'], safe='')}")  # nobody can use it
        raise
    if before:
        try:
            _end(Remote(name, before))
        except RemoteError as error:
            print(f"unop-remote: warning: the earlier lease {text(before['session_id'])} of this profile is not ended: {error}", file=sys.stderr)
    print(f"Connected to {own.url} as {text(lease.get('user'))} ({text(', '.join(map(str, lease.get('roles') or [])))}).\n"
          f"Profile {name}, session {text(lease['session_id'])}, until {_when(lease.get('expires_at'))}.\nEnd it with: unop-remote disconnect" + (f" --remote {name}" if name != "default" else ""))
    return 0


def _end(remote: Remote) -> int:
    """End the lease of a profile. A lease that has ended is no error."""
    try:
        return int(remote.call("DELETE", f"/api/sessions/{quote(remote.table['session_id'], safe='')}")["revoked"])
    except RemoteError as error:
        if error.status == 401:
            return 0
        raise


def disconnect(remote: Remote, every: bool) -> int:
    if every:
        rows = remote.rows("/api/sessions")
        me = next((row.get("user") for row in rows if row.get("current")), None)
        for row in rows:
            if row.get("user") == me and not row.get("current") and not row.get("revoked_at") and me is not None:
                remote.call("DELETE", f"/api/sessions/{quote(str(row.get('session_id')), safe='')}")
    try:
        _end(remote)
    except RemoteError as error:
        raise RemoteError(f"{error}. The lease did NOT end, and this computer keeps it. Try again, or ask an admin to end {remote.table['session_id']}") from None
    save({name: table for name, table in load().items() if name != remote.name})
    print(f"Disconnected from {remote.url}." + (" All your sessions on this server have ended." if every else ""))
    return 0


def status(remote: Remote) -> int:
    rows, approvals = remote.rows("/api/sessions"), remote.rows("/api/approvals" if remote.table.get("hub") else remote.place("", "", "") + "/approvals")
    mine = next((row for row in rows if row.get("current")), {})
    print(f"Server    {remote.url}{' (hub)' if remote.table.get('hub') else ''}\nUser      {text(mine.get('user'))} ({text(', '.join(map(str, mine.get('roles') or [])))})\n"
          f"Session   {text(mine.get('session_id'))} {text(mine.get('label'))}, until {_when(mine.get('expires_at'))}")
    if remote.table.get("hub"):
        nodes = remote.rows("/api/nodes")
        print(f"Servers   {sum(row.get('reachable') is True for row in nodes)} of {len(nodes)} answer, {sum(row.get('halted') is True for row in nodes)} stopped")
    else:
        print(f"Stopped   {'yes. New runs are blocked' if remote.call('GET', remote.place('', '', '') + '/status').get('halted') else 'no'}")
    print(f"Approvals {len(approvals)} open")
    if approvals:
        _table([("APPROVAL", "WORKFLOW", "REQUEST"), *((text(row.get("approval_id")), text(row.get("workflow")), text(row.get("request"))[:120]) for row in approvals)])
    return 0


def runs(remote: Remote, limit: int) -> int:
    hub = remote.table.get("hub")
    rows = remote.rows("/api/runs")[:limit] if hub else remote.rows(f"{remote.place('', '', '')}/runs?limit={limit}")
    if not rows:
        print("No runs yet.")
        return 0
    _table([("RUN ID", "STATE", "CREATED", *(["SERVER"] if hub else []), "WORKFLOW"),
            *((text(row.get("run_id")), text(row.get("state")), _when(row.get("created_at")), *([text(row.get("node"))] if hub else []), text(row.get("workflow"))) for row in rows)])
    return 0


def logs(remote: Remote, run_id: str, follow: bool) -> int:
    base, seq = f"{remote.place('runs', 'run_id', run_id)}/runs/{quote(run_id, safe='')}", 0
    while True:
        ended = not follow or remote.call("GET", base).get("state") in ENDED  # before the events: the last event is then in them
        for row in remote.rows(f"{base}/events"):
            if isinstance(row.get("seq"), int) and row["seq"] > seq:
                seq = row["seq"]
                print(f"{seq:>6}  {_when(row.get('at'))}  {text(row.get('type')):<24}  {text(row.get('payload'))}", flush=True)
        if ended:
            return 0
        time.sleep(POLL_S)


def approve(remote: Remote, approval_id: str, grant: bool) -> int:
    reply = remote.call("POST", f"{remote.place('approvals', 'approval_id', approval_id)}/approvals/{quote(approval_id, safe='')}", {"grant": grant})
    print(f"{'Approved' if grant else 'Denied'}. Run {text(reply.get('run_id'))}: {text(reply.get('state'))}")
    return 0


def rollback(remote: Remote, run_id: str) -> int:
    reply = remote.call("POST", f"{remote.place('runs', 'run_id', run_id)}/runs/{quote(run_id, safe='')}/rollback", {})
    print(f"Run {text(reply.get('run_id'))}: {text(reply.get('state'))}")
    return 0


def sessions(remote: Remote) -> int:
    rows = [row for row in remote.rows("/api/sessions") if not row.get("revoked_at") and float(row.get("expires_at") or 0) > time.time()]
    _table([("SESSION", "USER", "LABEL", "KIND", "LAST SEEN", "UNTIL", ""), *((text(row.get("session_id")), text(row.get("user")), text(row.get("label")), text(row.get("kind")),
            _when(row.get("last_seen_at")), _when(row.get("expires_at")), "this computer" if row.get("current") else "") for row in rows)])
    return 0


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--remote", metavar="PROFILE", type=profile_name, default=argparse.SUPPRESS, help="the saved server. Default: UNOP_REMOTE, or 'default'")
    parser = argparse.ArgumentParser(prog="unop-remote", parents=[common], description="Use an unop-daemon or unop-hub on a different computer. You can end each session at once.")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help, description=help, parents=[common])

    new = add("connect", "Exchange your token for a lease of this computer. The token is not saved.")
    new.add_argument("url", help="for example https://unop.example.com, or http://127.0.0.1:7070 through an SSH tunnel")
    new.add_argument("--label", required=True, help="the name of this computer in the list of sessions")
    new.add_argument("--ttl", type=seconds, help="the life of the lease: 30m, 8h, 2d. Default: 8h. The operator sets the maximum")
    new.add_argument("--profile", type=profile_name, help="save the server with this name. Default: --remote, or 'default'")
    new.add_argument("--token-ref", metavar="REF", help="env://NAME or file:///path of your token. Default: the program asks for it")
    new.add_argument("--workspace", help="use this workspace of the daemon. Default: its default workspace")
    new.add_argument("--allow-http", action="store_true", help="permit http:// to a different computer. Each program in that network can then read your token")
    for name, help in (("ca", "CA of the server, if it has a private certificate"), ("cert", "your client certificate (mTLS)"), ("key", "the private key of --tls-cert")):
        new.add_argument(f"--tls-{name}", metavar="FILE", help=help)
    add("status", "Show the server, your session, and the open approvals.")
    add("runs", "List the newest runs.").add_argument("--limit", type=int, default=20, metavar="N", help="default: %(default)s")
    log = add("logs", "Print the newest events of a run.")
    log.add_argument("run_id")
    log.add_argument("-f", "--follow", action="store_true", help="wait for new events until the run ends")
    decide = add("approve", "Approve an open request. The run then continues.")
    decide.add_argument("approval_id")
    decide.add_argument("--deny", action="store_true", help="deny it")
    add("rollback", "Undo the applied calls of a run.").add_argument("run_id")
    add("sessions", "List the live sessions: yours, or those of all users if you are an admin.")
    add("disconnect", "End the lease of this computer on the server, and forget it here.").add_argument("--all", action="store_true", help="end each of your sessions on this server")
    add("revoke", "End one session.").add_argument("session_id")
    add("revoke-user", "End each session of a user. For an admin.").add_argument("user")
    add("revoke-all", "End each session of all users, also this one. For an admin.")
    return parser


def _run(args: argparse.Namespace) -> int:
    if args.command == "connect":
        return connect(args)
    remotes = load()
    if args.remote not in remotes:
        raise RemoteError(f"no profile {args.remote}. Connect first: unop-remote connect URL --label NAME" + (f". Saved profiles: {', '.join(remotes)}" if remotes else ""))
    remote = Remote(args.remote, remotes[args.remote])
    match args.command:
        case "status":
            return status(remote)
        case "runs":
            return runs(remote, args.limit)
        case "logs":
            return logs(remote, args.run_id, args.follow)
        case "approve":
            return approve(remote, args.approval_id, not args.deny)
        case "rollback":
            return rollback(remote, args.run_id)
        case "sessions":
            return sessions(remote)
        case "disconnect":
            return disconnect(remote, args.all)
        case "revoke":
            count = remote.call("DELETE", f"/api/sessions/{quote(args.session_id, safe='')}")["revoked"]
        case "revoke-user":
            count = remote.call("POST", f"/api/sessions/revoke-user/{quote(args.user, safe='')}", {})["revoked"]
        case _:
            count = remote.call("POST", "/api/sessions/revoke-all", {})["revoked"]
    print(f"{text(count)} session{'' if count == 1 else 's'} ended.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "remote"):
        try:
            args.remote = profile_name(os.environ.get("UNOP_REMOTE") or "default")
        except argparse.ArgumentTypeError as error:
            parser.error(f"UNOP_REMOTE: {error}")
    try:
        return _run(args)
    except RemoteError as error:
        ended = error.status == 401 and args.command != "connect"
        print(f"unop-remote: {'your session has ended. Connect again: unop-remote connect URL --label NAME' if ended else error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"unop-remote: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
