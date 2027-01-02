import asyncio
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import unop_codeword
from unop.contracts import Action, Request
from unop_codeword import VARIABLE, CodewordDriver, new


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    return tmp_path / ".config/unop/codewords.json"


def ask(word: str | None, digest: str = "a", run: str = "run-1", attempts: int = 5) -> bool | None:
    if word is not None:
        os.environ[VARIABLE] = word
    action = Action(digest, run, "step", Request("api", "POST", "https://x/y", {}), None, 0)
    try:
        return asyncio.run(CodewordDriver(attempts=attempts).ask(action))
    finally:
        os.environ.pop(VARIABLE, None)


def test_one_word_approves_one_action(capsys: pytest.CaptureFixture[str]) -> None:
    word = new()
    assert ask(None) is None  # no answer yet
    assert ask(word) is True
    new()  # a different word is available
    assert ask(word, "b") is None and ask(word, "a") is None  # also not the same action again
    assert "https://x/y" in capsys.readouterr().err


def test_file_has_only_a_hash(store: Path) -> None:
    word = new("omega-tango-9")
    text = store.read_text()
    assert word not in text and store.stat().st_mode & 0o777 == 0o600
    assert ask(word) is True


def test_wrong_words_lock() -> None:
    word = new()
    assert [ask("wrong-word", attempts=3) for _ in range(3)] == [None, None, False]
    assert ask(word) is None  # all words are removed


def test_used_word_is_not_a_wrong_attempt() -> None:
    first, second = new(), new()
    assert ask(first) is True
    assert [ask(first, attempts=2) for _ in range(4)] == [None] * 4
    assert ask(second, attempts=2) is True


def test_expired_word_and_word_of_a_different_run() -> None:
    old = new(hours=0.00001)
    time.sleep(0.1)
    assert ask(old) is None
    bound = new(run_id="run-2")
    assert ask(bound) is None and ask(bound, run="run-2") is True


def test_damaged_file_does_not_approve(store: Path) -> None:
    word = new()
    store.write_text("{")
    assert ask(word) is None


def test_short_word_is_refused() -> None:
    with pytest.raises(ValueError):
        new("short")


CODE = """import asyncio, sys
from unop.contracts import Action, Request
from unop_codeword import CodewordDriver
print(asyncio.run(CodewordDriver().ask(Action(sys.argv[1], "r", "s", Request("api", "POST", "https://x", {}), None, 0))))"""


def test_two_processes_cannot_use_the_same_word() -> None:
    environment = os.environ | {VARIABLE: new(), "PYTHONPATH": os.pathsep.join(sys.path)}

    def race(digest: str) -> str:
        return subprocess.run([sys.executable, "-c", CODE, digest], env=environment, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60).stdout.strip()

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(race, "abcd")) == ["None", "None", "None", "True"]


def test_terminal_does_not_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    word = new()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("getpass.getpass", lambda prompt: word)
    assert ask(None) is True


WORKFLOW = '''# /// script
# [tool.unop]
# name = "codeword-test"
# tools = ["ship"]
# ///
from unop import Workflow
from unop.contracts import AgentDone, RunnerCapabilities, RunnerSpec, ToolCall
class Model:
    def spec(self, model): return RunnerSpec("m", "1", "m", {}, RunnerCapabilities("strict", False, "restart_step"))
    async def start(self, req, invoke):
        return AgentDone([await invoke(ToolCall(n, "ship", {"n": n})) for n in "12"], "m", {})
wf = Workflow(runner=Model())
@wf.tool(irreversible=True)
async def ship(tool, n: str): return "shipped " + n
@wf.step("go")
async def go(ctx): return await ctx.agent.run("go", output_type=list, tools=["ship"])
'''


def test_cli_needs_one_word_for_each_action(tmp_path: Path) -> None:
    plugin = tmp_path / ".config/unop/plugins/codeword"
    plugin.mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["approval:codeword"]\nentrypoint = "unop_codeword:CodewordDriver"\n')
    (tmp_path / ".config/unop/policy.toml").write_text('approval = "codeword"\ntools = ["ship"]\n')
    (tmp_path / "workflow.py").write_text(WORKFLOW)

    def cli(*args: str, module: str = "unop.cli", **extra: str) -> str:
        return subprocess.run([sys.executable, "-m", module, *args], cwd=tmp_path, stdin=subprocess.DEVNULL, text=True,
                              env=os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)} | extra, capture_output=True,
                              timeout=60).stdout

    words = [cli("new", module="unop_codeword").strip() for _ in range(2)]
    run = json.loads(cli("run", "workflow.py", "--json"))
    assert run["state"] == "WAITING_APPROVAL"
    assert json.loads(cli("resume", run["run_id"], "--json", UNOP_CODEWORD=words[0]))["state"] == "WAITING_APPROVAL"
    assert json.loads(cli("resume", run["run_id"], "--json", UNOP_CODEWORD=words[0]))["state"] == "WAITING_APPROVAL"
    result = json.loads(cli("resume", run["run_id"], "--json", UNOP_CODEWORD=words[1]))
    assert (result["state"], result["output"]) == ("SUCCEEDED", ["shipped 1", "shipped 2"])


# Negative tests.

ONE_CALL = WORKFLOW.replace('for n in "12"', 'for n in "1"')


class Box:
    def __init__(self, root: Path) -> None:
        self.root = root
        plugin = root / ".config/unop/plugins/codeword"
        plugin.mkdir(parents=True)
        (plugin / "plugin.toml").write_text('[plugin]\nprovides = ["approval:codeword"]\nentrypoint = "unop_codeword:CodewordDriver"\n')
        (root / ".config/unop/policy.toml").write_text('approval = "codeword"\ntools = ["ship"]\n')
        (root / "workflow.py").write_text(ONE_CALL)
        self.shown = ""

    def cli(self, *args: str, module: str = "unop.cli", **extra: str) -> str:
        done = subprocess.run([sys.executable, "-m", module, *args], cwd=self.root, stdin=subprocess.DEVNULL, text=True,
                              env={"PATH": os.environ["PATH"], "HOME": str(self.root), "PYTHONPATH": os.pathsep.join(sys.path)} | extra,
                              capture_output=True, timeout=60)
        if module == "unop.cli":
            self.shown += done.stdout + done.stderr
        return done.stdout

    def start(self) -> str:
        run = json.loads(self.cli("run", "workflow.py", "--json"))
        assert run["state"] == "WAITING_APPROVAL"
        return str(run["run_id"])

    def resume(self, run: str, word: str) -> str:
        out = self.cli("resume", run, "--json", UNOP_CODEWORD=word)
        return str(json.loads(out)["state"]) if out else "REFUSED"


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_concurrent_resumes_spend_one_word_one_time(box: Box) -> None:
    runs = [box.start() for _ in range(3)]
    word = box.cli("new", module="unop_codeword").strip()
    with ThreadPoolExecutor(6) as pool:  # each run also has two owners that compete
        states = list(pool.map(lambda run: box.resume(run, word), runs * 2))
    assert states.count("SUCCEEDED") >= 1
    final = [json.loads(box.cli("resume", run, "--json"))["state"] for run in runs]
    assert sorted(final) == ["SUCCEEDED", "WAITING_APPROVAL", "WAITING_APPROVAL"]
    files = {path: path.read_bytes() for path in box.root.rglob("*") if path.is_file()}
    assert any(path.name == "journal.db" for path in files)
    assert not [path for path, data in files.items() if word.encode() in data] and word not in box.shown


def test_expired_word_does_not_approve(box: Box) -> None:
    run = box.start()
    word = box.cli("new", module="unop_codeword").strip()
    store = box.root / ".config/unop/codewords.json"
    data = json.loads(store.read_text())
    data["words"][0]["expires_at"] = time.time() - 1
    store.write_text(json.dumps(data))
    assert box.resume(run, word) == "WAITING_APPROVAL"


def test_store_has_a_salted_memory_hard_hash(box: Box) -> None:
    words = [box.cli("new", module="unop_codeword").strip() for _ in range(2)]
    items = json.loads((box.root / ".config/unop/codewords.json").read_text())["words"]
    assert len({item["salt"] for item in items}) == 2 and all(len(item["salt"]) == 32 for item in items)
    assert [unop_codeword._hash(word, item["salt"]) for word, item in zip(words, items)] == [item["hash"] for item in items]
    assert unop_codeword._hash("same-word", "00" * 16) != unop_codeword._hash("same-word", "01" * 16)
