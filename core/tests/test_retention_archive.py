"""Archives, prune, and blobs: V01_CONTRACT.md section 3.26."""

import gzip
import hashlib
import json
import lzma
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from support import SECRET, Sandbox
from unop import blobs, cli, retention
from unop.journal import Journal
from unop.manifest import digest
from unop.schema import Retention

ARGS: dict[str, Any] = {"workflow_id": "w", "code_digest": "c", "config_digest": "c", "manifest_digest": "m"}
CALL = {"attempt_id": "a", "generation": 0, "risk": "read", "request": "{}", "request_digest": "d", "external_key": "e"}
BIG = json.dumps("x" * 100_000)
OPEN = {"": open, ".gz": gzip.open, ".xz": lzma.open}


@pytest.fixture
def folder(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(home)
    return home


def policy(home: Path, text: str) -> None:
    (home / ".config/unop").mkdir(parents=True, exist_ok=True)
    (home / ".config/unop/policy.toml").write_text(text)


def add(journal: Journal, run_id: str, state: Any = "SUCCEEDED", *, parent: str | None = None, output: str = "1") -> None:
    epoch = journal.create_run(run_id, parent_run_id=parent, **ARGS)
    if state != "RUNNING":
        journal.set_run(run_id, epoch, "RUNNING", state, **({"output": output} if state == "SUCCEEDED" else {}))


def names(root: Path) -> set[str]:
    with sqlite3.connect(root / ".runtime/journal.db") as database:
        return {name for (name,) in database.execute("SELECT run_id FROM runs")}


@pytest.mark.parametrize(("codec", "suffix"), [("gzip", ".gz"), ("xz", ".xz"), ("none", "")])
def test_archive_prune_and_verify(folder: Path, capsys: pytest.CaptureFixture[str], codec: str, suffix: str) -> None:
    journal = Journal(folder / ".runtime", codec)
    add(journal, "old", output=BIG)
    add(journal, "failed", "FAILED")
    add(journal, "live", "RUNNING")
    journal.close()
    assert cli.main(["journal", "archive", "--before", "0s", "--compress", codec]) == 0
    [file] = (folder / ".runtime/archive").iterdir()
    assert file.name.endswith(".ndjson" + suffix) and file.stat().st_mode & 0o077 == 0
    with OPEN[suffix](file, "rt") as text:
        lines = [json.loads(line) for line in text]
    assert [line["run"]["run_id"] for line in lines] == ["old", "failed"] and lines[0]["run"]["output"] == BIG
    assert cli.main(["journal", "archive", "--before", "0s"]) == 0 and "no finished run" in capsys.readouterr().out

    assert cli.main(["journal", "prune", "--before", "0s", "--vacuum"]) == 0
    out = capsys.readouterr().out
    assert "2 runs deleted" in out and "no archive" not in out
    assert names(folder) == {"live"} and list((folder / ".runtime/blobs").iterdir()) == []
    assert cli.main(["verify-log"]) == 0
    out = capsys.readouterr().out
    assert out.count("OK ") == 3 and "BAD" not in out
    assert cli.main(["verify-log", "old"]) == 0
    with sqlite3.connect(folder / ".runtime/journal.db") as database:
        [(seq, anchor)] = database.execute("SELECT max_seq, anchor_hash FROM checkpoints WHERE run_id = 'old'")
        assert (seq, anchor) == (lines[0]["events"][-1]["seq"], lines[0]["events"][-1]["row_hash"])
        with pytest.raises(sqlite3.IntegrityError):
            database.execute("DELETE FROM events WHERE run_id = 'live'")
    journal = Journal(folder / ".runtime")
    with pytest.raises(LookupError, match="was used"):
        add(journal, "old")
    with pytest.raises(LookupError, match="unop journal prune"):
        journal.run("old")
    journal.close()


def test_a_changed_archive_is_found(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    journal = Journal(folder / ".runtime")
    add(journal, "a")
    add(journal, "b")
    journal.close()
    cli.main(["journal", "archive", "--before", "0s", "--compress", "none"])
    cli.main(["journal", "prune", "--before", "0s"])
    [file] = (folder / ".runtime/archive").iterdir()
    good = file.read_text()
    lines = [json.loads(line) for line in good.splitlines()]
    lines[0]["run"]["output"] = "2"
    file.write_text("".join(json.dumps(line) + "\n" for line in lines))
    capsys.readouterr()
    assert cli.main(["verify-log"]) == 1
    out = capsys.readouterr().out
    assert "BAD  a" in out and "OK   b" in out
    lines = [json.loads(line) for line in good.splitlines()]
    lines[1]["events"].pop()  # the rest is a correct chain, but it does not have the end that the journal kept
    lines[1]["run"] |= {"state": "RUNNING", "output": None}
    file.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert cli.main(["verify-log"]) == 1
    assert "BAD  b  the archive does not have the last event" in capsys.readouterr().out
    file.write_text(good[:-20])
    assert cli.main(["verify-log"]) == 1
    file.unlink()
    capsys.readouterr()
    assert cli.main(["verify-log"]) == 0 and "not in an archive of this directory" in capsys.readouterr().out


STATES = ["RUNNING", "PAUSED", "WAITING_APPROVAL", "NEEDS_OPERATOR", "ROLLING_BACK", "ROLLBACK_FAILED"]


@pytest.mark.parametrize("state", STATES)
def test_a_run_that_is_not_finished_stays(folder: Path, state: str) -> None:
    journal = Journal(folder / ".runtime")
    add(journal, "r")
    journal.connection.execute("UPDATE runs SET state = ?", (state,))
    assert journal.prune_run("r") == []
    journal.close()
    assert cli.main(["journal", "prune", "--before", "0s", "--max-bytes", "1"]) == 0
    assert names(folder) == {"r"}


def test_a_run_and_its_subflows_go_together(folder: Path) -> None:
    journal = Journal(folder / ".runtime")
    add(journal, "waits", "RUNNING")
    add(journal, "child", parent="waits")
    add(journal, "top")
    add(journal, "middle", parent="top")
    add(journal, "leaf", "FAILED", parent="middle")
    assert journal.prune_run("child") == [] and journal.prune_run("middle") == []  # the rollback of the parent needs them
    assert retention.prune(journal, time.time() + 1, 0, keep_failed=True).runs == []
    done = retention.prune(journal, time.time() + 1, 0)
    assert done.runs == ["leaf", "middle", "top"] == done.without_archive and done.kept == 1
    journal.close()
    assert names(folder) == {"waits", "child"}


def test_a_run_with_an_owner_or_a_user_stays(folder: Path) -> None:
    owner, other = Journal(folder / ".runtime"), Journal(folder / ".runtime")
    add(owner, "held")
    assert other.prune_run("held") == []
    owner.close()
    other.connection.execute("INSERT INTO step_attempts (attempt_id, run_id, step_id, step_key, attempt_no, state) VALUES ('a', 'held', 's', 'k', 1, 'SUCCEEDED')")
    add(other, "fork")
    other.connection.execute("INSERT INTO step_attempts (attempt_id, run_id, step_id, step_key, attempt_no, state, pinned_from) VALUES ('b', 'fork', 's', 'k', 1, 'SUCCEEDED', 'a')")
    assert other.prune_run("held") == []
    assert other.prune_run("fork") == ["fork"] and other.prune_run("held") == ["held"]
    other.close()


def test_an_event_after_the_archive_makes_it_incomplete(folder: Path) -> None:
    journal = Journal(folder / ".runtime")
    add(journal, "r")
    retention.archive(journal, folder, Retention(), None)
    journal.set_control("r", "kill")
    done = retention.prune(journal, time.time() + 1, 0)
    assert done.runs == ["r"] == done.without_archive
    journal.close()


def test_the_size_limit_deletes_the_oldest_runs(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    journal = Journal(folder / ".runtime", "none")
    for number in range(6):
        add(journal, f"r{number}", output=json.dumps(str(number) * 200_000))
    used = journal.used_bytes()
    assert used is not None and used > 1_200_000
    journal.close()
    assert cli.main(["journal", "prune"]) == 0 and len(names(folder)) == 6  # 90 days and 5 GiB
    assert cli.main(["journal", "prune", "--max-bytes", str(used - 300_000)]) == 0
    left = names(folder)
    assert "r5" in left and "r0" not in left and 3 <= len(left) <= 4
    assert len(list((folder / ".runtime/blobs").iterdir())) == len(left)


def test_equal_payloads_have_one_blob(folder: Path) -> None:
    journal = Journal(folder / ".runtime", "xz")
    add(journal, "r", "RUNNING")
    journal.set_attempt("a", 1, None, "RUNNING", run_id="r", step_id="s", step_key="k", attempt_no=1)
    for ordinal, name in enumerate(("one", "two")):
        journal.set_call(name, 1, None, "PLANNED", ordinal=ordinal, **CALL)
        journal.set_call(name, 1, "PLANNED", "DISPATCHED")
        journal.set_call(name, 1, "DISPATCHED", "APPLIED", response=BIG)
    [file] = (folder / ".runtime/blobs").iterdir()
    assert file.name == hashlib.sha256(BIG.encode()).hexdigest() and file.stat().st_size < 1000
    assert [row["response"] for row in journal.calls("a")] == [BIG, BIG]
    assert len(journal.connection.execute("SELECT response FROM tool_calls").fetchone()[0]) < 200
    file.write_bytes(b"none\n" + BIG.replace("x", "y").encode())
    with pytest.raises(blobs.BlobError, match="was changed"):
        journal.calls("a")
    file.unlink()
    with pytest.raises(blobs.BlobError, match="cannot read"):
        journal.calls("a")
    journal.close()
    small = blobs.Blobs(folder / "other")
    assert small.pack("x" * blobs.MIN_BYTES) == "x" * blobs.MIN_BYTES and not (folder / "other").exists()


def test_a_large_value_in_a_real_run(sandbox: Sandbox) -> None:
    sandbox.write('''
@wf.step("large")
async def large(ctx):
    return "x" * 100_000
''')
    result = sandbox.run()
    assert result.code == 0, result.err
    run_id = sandbox.run_id()
    assert len(list((sandbox.work / ".runtime/blobs").iterdir())) == 1
    assert sandbox.cli("replay", run_id, "--mode", "verify").code == 0
    assert sandbox.cli("verify-log").code == 0
    assert sandbox.cli("journal", "archive", "--before", "0s").code == 0
    assert sandbox.cli("journal", "prune", "--before", "0s").code == 0
    checked = sandbox.cli("verify-log")
    assert checked.code == 0 and "BAD" not in checked.out, checked.out


def test_a_secret_is_not_in_an_archive(folder: Path, monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes]) -> None:
    """The value came into the journal before its reference did."""
    monkeypatch.setenv("LATE", SECRET)
    journal = Journal(folder / ".runtime")
    add(journal, "r", "RUNNING")
    journal.set_attempt("a", 1, None, "RUNNING", run_id="r", step_id="s", step_key="k", attempt_no=1)
    journal.set_call("c", 1, None, "PLANNED", ordinal=0, **CALL | {"request": '{"secret_ref": "env://LATE"}', "request_digest": digest("request", {"secret_ref": "env://LATE"})})
    journal.set_run("r", 1, "RUNNING", "SUCCEEDED", output=json.dumps("x" * 70_000 + SECRET))
    journal.close()
    assert cli.main(["journal", "archive", "--before", "0s", "--stdout", "--compress", "none"]) == 0
    out = capsysbinary.readouterr().out
    assert SECRET.encode() not in out and b"[REDACTED]" in out
    assert cli.main(["journal", "archive", "--before", "0s"]) == 0
    capsysbinary.readouterr()
    assert cli.main(["verify-log"]) == 0 and b"a secret was removed later" in capsysbinary.readouterr().out


PLUGIN = '''
import json, shutil, zlib, io
from pathlib import Path

class Flip:
    """compress:flip: a small codec that is not in the standard library."""
    suffix = ".flip"
    def __init__(self, **settings): pass
    def open(self, file, mode):
        if mode == "rb":
            return io.BytesIO(bytes(255 - byte for byte in file.read()))
        return Out(file)

class Out(io.BytesIO):
    def __init__(self, file):
        super().__init__()
        self.file = file
    def close(self):
        if not self.closed:
            self.file.write(bytes(255 - byte for byte in self.getvalue()))
        super().close()

class Vault:
    def __init__(self, folder, fail=False): self.folder, self.fail = Path(folder), fail
    def put(self, file):
        if self.fail: raise RuntimeError("vault is closed")
        shutil.copy(file, self.folder / file.name)
        return f"vault://{file.name}"
'''


def test_the_plugin_seams(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugin = folder / ".config/unop/plugins/vault"
    plugin.mkdir(parents=True)
    (plugin / "cold_vault.py").write_text(PLUGIN)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["archive:vault"]\nentrypoint = "cold_vault:Vault"\n')
    (plugin.parent / "flip").mkdir()
    (plugin.parent / "flip/cold_flip.py").write_text(PLUGIN)
    (plugin.parent / "flip/plugin.toml").write_text('[plugin]\nprovides = ["compress:flip"]\nentrypoint = "cold_flip:Flip"\n')
    (folder / "nas").mkdir()
    text = f'[retention]\ncompression = "flip"\narchive = "vault"\narchive_dir = "cold"\n[plugins.vault]\nfolder = "{folder}/nas"\nfail = '
    policy(folder, text + "true\n")
    journal = Journal(folder / ".runtime", "flip")
    add(journal, "r", output=BIG)
    assert journal.run("r")["output"] == BIG
    journal.close()
    assert cli.main(["journal", "archive", "--before", "0s"]) == 1 and "vault is closed" in capsys.readouterr().err
    assert list((folder / "cold").iterdir()) == []
    policy(folder, text + "false\n")
    assert cli.main(["journal", "archive", "--before", "0s"]) == 0
    [file] = (folder / "nas").iterdir()
    assert file.name.endswith(".ndjson.flip") and f"vault://{file.name}" in capsys.readouterr().out
    assert cli.main(["journal", "prune", "--before", "0s"]) == 0 and cli.main(["verify-log"]) == 0
    assert "OK   r" in capsys.readouterr().out


def test_the_defaults_and_the_operator_files(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert Retention().model_dump() == {"hot_days": 90, "max_hot_bytes": 5_368_709_120, "compression": "gzip", "archive_dir": ".runtime/archive", "archive": None}
    policy(folder, "[retention]\nhot_days = 0\nmax_hot_bytes = 1_073_741_824\n")
    assert (retention.settings().hot_days, retention.settings().max_hot_bytes) == (0, 1 << 30)
    policy(folder, "[retention]\nhot_day = 1\n")
    Journal(folder / ".runtime").close()
    assert cli.main(["journal", "prune"]) == 1 and "hot_day" in capsys.readouterr().err
    policy(folder, "")
    for wrong in ("soon", "9", "2026-13-01"):
        assert cli.main(["journal", "prune", "--before", wrong]) == 1
    assert cli.main(["journal", "prune", "--max-bytes", "0"]) == 1
    assert retention.cutoff("2026-01-31") < retention.cutoff("1d") < time.time() - 86_000


def test_an_old_journal_gets_the_new_delete_rule(folder: Path) -> None:
    journal = Journal(folder / ".runtime")
    add(journal, "r")
    journal.connection.executescript("DROP TRIGGER events_no_delete; DROP TABLE checkpoints;"
                                     "CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'append-only'); END;")
    journal.close()
    journal = Journal(folder / ".runtime")
    assert journal.prune_run("r") == ["r"]
    journal.close()


def test_out_does_not_replace_a_file(folder: Path) -> None:
    journal = Journal(folder / ".runtime")
    add(journal, "r")
    journal.close()
    (folder / "mine").write_text("keep")
    assert cli.main(["journal", "archive", "--before", "0s", "--out", "mine"]) == 1 and (folder / "mine").read_text() == "keep"
    assert cli.main(["journal", "archive", "--before", "0s", "--out", "new.ndjson.gz"]) == 0
    assert [value["run"]["run_id"] for value in retention.read(folder / "new.ndjson.gz")] == ["r"]
