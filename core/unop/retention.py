"""Archives of finished runs, and the deletion of old runs: V01_CONTRACT.md section 3.26.

An archive is NDJSON: one line for each run, with all its rows and events. The text of a large payload is in the line.
Nothing here runs without a command of a person or a schedule.
"""

import base64
import contextlib
import json
import os
import re
import secrets
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from . import blobs, plugins, policy
from .contracts import ArchiveSink, Compressor
from .defaults.secrets import LocalSecretProvider, Redactor
from .journal import FINISHED, Journal, Row
from .schema import Retention

FORMAT = 1
DAY = 86400
UNITS = {"s": 1, "m": 60, "h": 3600, "d": DAY, "w": 7 * DAY}
TABLES = {"attempts": "SELECT * FROM step_attempts WHERE run_id = ? ORDER BY rowid",
          "calls": "SELECT c.* FROM tool_calls c JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ? ORDER BY c.rowid",
          "approvals": "SELECT p.* FROM approvals p JOIN tool_calls c USING (call_id) JOIN step_attempts a USING (attempt_id) WHERE a.run_id = ? ORDER BY p.rowid",
          "steers": "SELECT * FROM steers WHERE run_id = ? ORDER BY rowid",
          "events": "SELECT * FROM events WHERE run_id = ? ORDER BY seq"}
LAST = "(SELECT {} FROM events e WHERE e.run_id = r.run_id ORDER BY e.seq DESC LIMIT 1)"


class RetentionError(Exception):
    """The command is not possible."""


class Pruned(NamedTuple):
    runs: list[str]
    without_archive: list[str]
    kept: int  # old finished runs that stay. See Journal.prune_run


def settings() -> Retention:
    return policy.retention(policy.load_operator_layers(policy.operator_policy_paths()))


def cutoff(text: str) -> float:
    """An age such as 90d, 12h, or 30m, or an ISO 8601 date in local time."""
    try:
        if match := re.fullmatch(r"(\d{1,9})([smhdw])", text):
            return time.time() - int(match[1]) * UNITS[match[2]]
        return datetime.fromisoformat(text).timestamp()
    except (ValueError, OverflowError, OSError):
        raise RetentionError(f"{text!r} is not an age such as 90d or 12h, and not a date such as 2026-01-31") from None


def finished(journal: Journal, before: float | None) -> list[Row]:
    """The finished runs with no event since 'before', oldest first."""
    return [dict(row) for row in journal.connection.execute(
        f"SELECT r.run_id, {LAST.format('e.at')} AS at, {LAST.format('e.seq')} AS seq, r.parent_run_id FROM runs r WHERE r.state IN ({', '.join('?' * len(FINISHED))}) ORDER BY r.rowid", FINISHED)
        if before is None or row["at"] is None or row["at"] < before]


def redactor(requests: Iterable[str]) -> Redactor:
    """The secrets that the requests name and that this process can read. The rows are redacted. This also removes a value that was not a secret then."""
    found = []
    for ref in {str(json.loads(text).get("secret_ref")) for text in requests}:
        if ref.startswith(("env://", "file://")):
            with contextlib.suppress(LookupError, OSError, ValueError):
                value = LocalSecretProvider().resolve(ref, origin="")
                found += [value, value.partition(" ")[2]]
    return Redactor(found)


def record(journal: Journal, run_id: str) -> dict[str, Any]:
    """All rows of one run, as JSON."""
    def plain(row: Mapping[str, Any]) -> Row:
        return {name: base64.b64encode(value).decode() if isinstance(value, bytes) else value for name, value in journal.unpack(dict(row)).items() if name != "rowid"}

    with journal.snapshot():
        return {"format": FORMAT, "run": plain(journal.run(run_id)),
                **{name: [plain(row) for row in journal.connection.execute(sql, (run_id,))] for name, sql in TABLES.items()}}


def write(journal: Journal, run_ids: Iterable[str], file: BinaryIO, compressor: Compressor) -> list[Row]:
    """Write one line for each run. Return the ends of the chains."""
    clean, ends = redactor(row["request"] for row in journal.connection.execute("SELECT DISTINCT request FROM tool_calls")), []
    with blobs.stream(compressor, file, "wb") as out:
        for run_id in run_ids:
            value = record(journal, run_id)
            safe = redactor(row["request"] for row in value["calls"]).clean(clean.clean(value))  # also the secret of a request that is a blob
            if safe != value:
                safe["redacted"] = True  # the hashes of the events do not agree with the new text
            out.write(json.dumps(safe, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
            last = value["events"][-1] if value["events"] else {"seq": 0, "row_hash": None}
            ends.append({"run_id": run_id, "seq": last["seq"], "hash": last["row_hash"] or ""})
    return ends


def folder(root: Path, table: Retention) -> Path:
    return root / table.archive_dir


def archive(journal: Journal, root: Path, table: Retention, before: float | None, out: Path | None = None) -> tuple[Path | None, str, int]:
    """Write the finished runs to a new file, and give it to the sink. Return the file, its address, and the number of runs.

    Without 'out', a run that an archive has completely is not written again.
    """
    known = {row["run_id"]: row["max_seq"] for row in journal.connection.execute("SELECT run_id, max_seq FROM checkpoints WHERE archive IS NOT NULL")} if out is None else {}
    ids = [row["run_id"] for row in finished(journal, before) if known.get(row["run_id"]) != row["seq"]]
    if not ids:
        return None, "", 0
    compressor = blobs.codec(table.compression)
    path = out or folder(root, table) / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}.ndjson{compressor.suffix}"
    layers = policy.load_operator_layers(policy.operator_policy_paths())
    sink: ArchiveSink | None = plugins.start("archive", table.archive, layers) if table.archive else None  # before the work: its settings can be wrong
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        raise RetentionError(f"{path} exists")
    part = path.with_name(f"{path.name}.{secrets.token_hex(4)}.part")
    try:
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            ends = write(journal, ids, file, compressor)
            file.flush()
            os.fsync(file.fileno())
        part.replace(path)
        blobs.sync(path.parent)
    finally:
        part.unlink(missing_ok=True)
    try:
        address = str(sink.put(path) if sink else path.resolve())
    except Exception as error:  # the runs stay in the journal, thus the next command writes them again
        path.unlink()
        raise RetentionError(f"archive {table.archive} failed, and no run is marked as archived: {type(error).__name__}: {error}") from error
    for end in ends:
        journal.mark_archived(end["run_id"], end["seq"], end["hash"], address)
    return path, address, len(ends)


def _weights(journal: Journal) -> dict[str, int]:
    """About how many bytes each run uses."""
    def total(*columns: str) -> str:
        return " + ".join(f"coalesce(length({column}), 0)" for column in columns)

    parts = {"runs r": total("r.input", "r.output"), "step_attempts r": total("r.output", "r.trace", "r.error", "r.continuation"),
             "events r": total("r.payload", "r.type"), "tool_calls c JOIN step_attempts r USING (attempt_id)": total("c.request", "c.response", "c.undo_data")}
    found: dict[str, int] = {}
    for tables, size in parts.items():
        for row in journal.connection.execute(f"SELECT r.run_id, sum({size}) + 200 * count(*) AS size FROM {tables} GROUP BY r.run_id"):
            found[row["run_id"]] = found.get(row["run_id"], 0) + int(row["size"])
    for run_id, stored in journal.blob_bytes():
        found[run_id] = found.get(run_id, 0) + stored
    return found


def prune(journal: Journal, before: float | None, max_bytes: int, *, keep_failed: bool = False, vacuum: bool = False) -> Pruned:
    """Delete the finished runs before 'before', then the oldest ones until the journal has max_bytes. 0: no limit of the size."""
    gone: list[str] = []
    lost: list[str] = []

    def roots(before: float | None) -> list[str]:
        return [row["run_id"] for row in finished(journal, before) if row["parent_run_id"] is None]

    def delete(run_id: str, before: float | None) -> list[str]:
        ids = journal.prune_run(run_id, before, keep_failed=keep_failed)
        gone.extend(ids)
        lost.extend(id for id in ids if not (journal.checkpoint(id) or {}).get("archive"))
        return ids

    old = finished(journal, before) if before is not None else []
    for run_id in reversed(roots(before) if before is not None else []):  # a run is newer than the run whose output it uses
        delete(run_id, before)
    kept = len(old) - len(gone)
    if max_bytes:
        journal.clean_up()
        weights = _weights(journal)
        size: float = sum(weights.values())
        scale = 1.0
        if (used := journal.used_bytes()) is not None:
            scale, size = used / max(size, 1), used
        progress = True
        while size > max_bytes and progress:
            progress = False
            for run_id in roots(None):
                if size <= max_bytes:
                    break
                if ids := delete(run_id, None):  # none: a newer run can need it. The next round finds it again
                    size -= scale * sum(weights.get(id, 0) for id in ids)
                    progress = True
    journal.clean_up(vacuum=vacuum)
    return Pruned(gone, lost, kept)


# Archives that this computer can read.

def files(directory: Path) -> Sequence[Path]:
    """Oldest first: the name starts with the time."""
    return sorted(path for path in directory.glob("*.ndjson*") if path.suffix != ".part")


def codec_of(path: Path) -> Compressor:
    suffix = path.name.partition(".ndjson")[2]
    for item in blobs.BUILT_IN.values():
        if item.suffix == suffix:
            return blobs.codec(next(name for name, value in blobs.BUILT_IN.items() if value is item))
    operator = policy.load_operator_layers(policy.operator_policy_paths())
    for name in plugins.discover():
        kind, _, short = name.partition(":")
        if kind == "compress" and not policy.plugin_problem(operator, name) and (found := blobs.codec(short)).suffix == suffix:
            return found
    raise RetentionError(f"no codec reads {path.name}")


def lines(path: Path, limit: int = -1) -> Iterator[bytes]:
    """The lines of one archive, uncompressed. limit: the largest part of a line that one read gives."""
    compressor = codec_of(path)
    try:
        with open(path, "rb") as file, blobs.stream(compressor, file, "rb") as source:
            while line := source.readline(limit):
                yield line
    except Exception as error:  # each codec has its own errors
        raise RetentionError(f"cannot read {path.name}: {error}") from error


def parse(line: bytes, name: str) -> dict[str, Any]:
    try:
        value: dict[str, Any] = json.loads(line)
        if value["format"] != FORMAT or not isinstance(value["run"]["run_id"], str) or not all(isinstance(value[table], list) for table in TABLES):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise RetentionError(f"{name} has a line that is not a run of an archive") from None
    return value


def read(path: Path) -> Iterator[dict[str, Any]]:
    return (parse(line, path.name) for line in lines(path))
