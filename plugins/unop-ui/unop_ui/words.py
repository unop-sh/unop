"""Requests and plans in plain English, for a person who does not know HTTP, SQL, or SSH."""

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

PLACES = {"http": "the web service", "postgres": "the database", "mysql": "the database", "ssh": "the computer", "smtp": "the mail server",
          "imap": "the mailbox on", "pop3": "the mailbox on", "k8s": "the cluster", "a2a": "the agent at"}
ACTS = {"GET": "Read from", "HEAD": "Read from", "POST": "Send data to", "PUT": "Replace data on", "PATCH": "Change data on", "DELETE": "Delete from",
        "QUERY": "Read data from", "EXECUTE": "Change data in", "EXEC": "Run a command on", "SEND": "Send a message through",
        "SEARCH": "Search in", "FETCH": "Read a message in", "LIST": "List what is in", "RETR": "Read a message in", "MOVE": "Move a message in",
        "SCALE": "Change the number of copies in", "RESTART": "Restart a part of", "APPLY": "Change a part of", "LOGS": "Read the logs of", "DISCOVER": "Ask for the abilities of"}
GATES = {"allow": "without a question", "ask": "asks a person first", "deny": "is refused by a rule", "unknown": "is decided when it runs"}
READS = ("GET", "HEAD", "QUERY", "SEARCH", "FETCH", "LIST", "RETR", "LOGS", "DISCOVER")
ALONE = "One person answers yes or no."


def place(url: str, type: str = "") -> str:
    """The database ops on db.example.com, for postgres://app@db.example.com:5432/ops. A name before @ is not shown."""
    parts = urlsplit(url)
    kind = type or (parts.scheme if parts.scheme in PLACES else parts.scheme.removesuffix("s"))
    host = parts.netloc.rpartition("@")[2]
    what = PLACES.get(kind) or f"the {kind} system"
    name = parts.path.strip("/").partition("/")[0]
    if what == "the database":
        return " ".join(filter(None, (what, name, "on", host)))
    return f"{what} {host}"


def request(op: str, target: str, type: str = "") -> str:
    """One sentence for a request with a full target. The exact text of the request is always near it."""
    if target.partition("://")[1] == "":  # a tool, or a question of the workflow
        return f"Use the tool {target}"
    return f"{ACTS.get(op, f'Do {op} on')} {place(target, type)}"


def summary(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """[{title, lines}] for a plan of 'unop check'. It says what the plan says, with fewer words. The plan itself decides nothing here."""
    handlers = plan["undo_functions"]
    types = {name: str(table.get("type", "http")) for name, table in plan["connections"].items()}
    reads: list[str] = []
    changes: list[str] = []
    for row in plan["requests"]:
        if row["in"] in handlers:
            continue
        line = f"{request(row['op'], row['target'], types.get(row['connection'], ''))} ({row['op']} {row['target']}): {GATES[row['gate']]}"
        if row["undo"] or row["irreversible"] or row["op"] not in READS:
            changes.append(line + (", can be undone" if row["undo"] else ", cannot be undone"))
        else:
            reads.append(line)
    for row in plan["tools"]:
        target = reads if row["risk"] == "read" else changes
        target.append(f"The AI can use the tool {row['tool']}: {GATES[row['gate']]}" + (", can be undone" if row["undo"] else ""))
    asks = bool(plan["approvals"]) or any(row["gate"] in ("ask", "unknown") for row in [*plan["requests"], *plan["tools"]])
    methods = [row for row in plan["plugins"] if row["seam"] == "approval"]
    parts = [("It can reach", [f"{place(str(table.get('base_url', '')), types[name])} (connection {name})" for name, table in plan["connections"].items()]),
             ("It reads", reads), ("It can change", changes or ([] if plan["subflows"] else ["Nothing."])),
             ("It asks a person", [f'"{row["reason"]}"' + (f" with {row['driver']}" if row["driver"] else "") for row in plan["approvals"]]),
             ("Who approves", [row.get("rule") or f"The approval method {row['name']} decides." for row in methods] or ([ALONE] if asks else []))]
    found = [{"title": title, "lines": lines} for title, lines in parts if lines]
    for name, inner in plan["subflows"].items():
        found += [part | {"title": f"{part['title']} (subflow {name})"} for part in summary(inner) if part["title"] != "Who approves"]
    return found
