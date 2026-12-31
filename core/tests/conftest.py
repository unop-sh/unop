from collections.abc import Iterator
from pathlib import Path

import pytest
from support import MockApi, Sandbox


@pytest.fixture
def api() -> Iterator[MockApi]:
    server = MockApi()
    yield server
    server.close()


@pytest.fixture
def sandbox(tmp_path: Path, api: MockApi) -> Sandbox:
    box = Sandbox(tmp_path, api)
    box.allow()
    return box


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tmp_path
