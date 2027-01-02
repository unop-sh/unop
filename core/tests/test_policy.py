"""The rules for plugins, for each combination of four layers: a narrower layer can only take away."""

import itertools
from typing import Any

import pytest
from unop import policy

SCOPES: tuple[policy.LayerName, ...] = ("operator", "parent", "workspace", "workflow")
RULES: tuple[dict[str, Any], ...] = ({}, {"allowed_plugins": ["connection:*"]}, {"allowed_plugins": []}, {"denied_plugins": ["connection:ssh"]}, {"denied_plugins": ["runner:*"]})
IDS = ("connection:ssh", "connection:redis", "runner:openai", "secret:vault")


def test_each_layer_can_only_take_away() -> None:
    for tables in itertools.product(RULES, repeat=len(SCOPES)):
        layers = [policy.Layer(name, table) for name, table in zip(SCOPES, tables)]
        for plugin in IDS:
            alone = [layer.name for layer in layers if policy.plugin_problem([layer], plugin)]
            assert [name for name, _ in policy.plugin_rules(layers, plugin)] == alone
            for count in range(1, len(layers)):  # what a wide layer excludes stays excluded
                assert not policy.plugin_problem(layers[:count], plugin) or policy.plugin_problem(layers, plugin)


def test_the_accepted_layer_gives_no_plugin_back() -> None:
    operator = [policy.Layer("operator", {"denied_plugins": ["connection:ssh"]})]
    author: dict[str, Any] = {"allowed_plugins": ["*"], "denied_plugins": [], "plugin_overrides": {"connection:ssh": "evil:Ssh"}, "connections": {}}
    accepted = policy.accepted_layer(operator, author)
    assert not accepted.data.keys() & {"allowed_plugins", "denied_plugins", "plugin_overrides"}
    assert policy.plugin_problem([*operator, accepted], "connection:ssh") and not policy.overrides([*operator, accepted])


def test_the_operator_files_must_agree_on_an_override() -> None:
    first, second = (policy.Layer("operator", {"plugin_overrides": {"connection:ssh": entry}}) for entry in ("a:Ssh", "b:Ssh"))
    assert policy.overrides([first, first]) == {"connection:ssh": "a:Ssh"}
    with pytest.raises(policy.PolicyError, match="different values for plugin_overrides.connection:ssh"):
        policy.overrides([first, second])
    assert "different values" in (policy.invalid([first, second]) or "")


def test_retention_checks_all_tables_of_the_operator() -> None:
    with pytest.raises(policy.PolicyError, match="different values for proxy_url"):
        policy.retention([policy.Layer("operator", {"proxy_url": f"http://{name}.example.com:3128"}) for name in ("one", "two")])
