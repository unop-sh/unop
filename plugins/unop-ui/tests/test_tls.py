"""TLS files."""

from pathlib import Path

import pytest
from unop_ui.tls import TlsError, client, context


def test_tls_files(tmp_path: Path) -> None:
    key = tmp_path / "key"
    key.write_text("x")
    key.chmod(0o644)
    assert context(None, None, None) is None
    for arguments, message in (((key, None, None), "together"), ((None, None, key), "together"), ((key, key, None), "chmod 600"),
                               ((tmp_path / "absent", tmp_path / "absent", None), "not valid")):
        with pytest.raises(TlsError, match=message):
            context(*arguments)
    with pytest.raises(TlsError, match="not valid"):
        client(str(tmp_path / "absent"), "", "")
