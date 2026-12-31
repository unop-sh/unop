"""contracts.py must agree with arch/V01_CONTRACT.md section 6."""

import ast
import json
import re
from pathlib import Path

import pytest
from unop import contracts


def test_contracts_match_the_specification() -> None:
    root = Path(__file__).parents[2]
    spec = root / "arch/V01_CONTRACT.md"
    if not spec.exists():
        pytest.skip("arch/V01_CONTRACT.md is git-ignored and not present in this checkout")
    block = re.search(r"```python\n(.*?)```", spec.read_text(), re.S)
    assert block
    code = ast.parse(Path(contracts.__file__).read_text())
    assert ast.dump(ast.Module(code.body[1:], [])) == ast.dump(ast.parse(block[1]))


def test_request_and_response_are_json_serializable() -> None:
    request = contracts.Request("api", "POST", "https://api.example.com/v1/items", {"json": {"a": [1, None]}}, "env://T")
    response = contracts.Response("call-1", "applied", 200, {"id": "a"})
    assert contracts.Request(**json.loads(json.dumps(request._asdict()))) == request
    assert contracts.Response(**json.loads(json.dumps(response._asdict()))) == response
