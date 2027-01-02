"""Core contract types and JSON serialization invariants."""

import json

from unop import contracts


def test_core_contract_exports() -> None:
    expected = ("Action", "AgentRequest", "AgentSuspended", "BlockedRequest", "ConnectionDriver", "Request", "Response", "Risk")
    for name in expected:
        assert hasattr(contracts, name), name


def test_request_and_response_are_json_serializable() -> None:
    request = contracts.Request("api", "POST", "https://api.example.com/v1/items", {"json": {"a": [1, None]}}, "env://T")
    response = contracts.Response("call-1", "applied", 200, {"id": "a"})
    assert contracts.Request(**json.loads(json.dumps(request._asdict()))) == request
    assert contracts.Response(**json.loads(json.dumps(response._asdict()))) == response
