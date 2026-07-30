from ati_shared_sdk.common.workflow_runtime.builtin_nodes import FeatureIndicatorPackNode
from ati_shared_sdk.common.workflow_runtime.feature_config_registry import (
    build_node_config_help,
    get_default_feature_node_config_template,
    get_formula_feature_dsl_contract,
    list_feature_node_config_template_summaries,
    list_indicator_definitions,
)


def test_every_feature_node_has_a_non_empty_default_config_template() -> None:
    for node_type in (
        "feature.indicator_pack",
        "feature.market_regime_classifier",
        "feature.asof_join",
        "feature.state_machine",
    ):
        template = get_default_feature_node_config_template(node_type)
        assert template is not None
        assert template["recommended"] is True
        assert template["config"]
        assert list_feature_node_config_template_summaries(node_type)


def test_indicator_catalog_covers_both_declarative_collections() -> None:
    definitions = list_indicator_definitions()
    names = {item["name"] for item in definitions}

    assert len(definitions) == 14
    assert {"ema", "atr", "session_vwap", "weighted_quadratic_regression"} <= names
    assert {"rsi", "adx", "lorentzian_classification", "liquidity_sweep"} <= names
    assert all(item["defaultOutputs"] for item in definitions)


def test_config_help_returns_one_level_at_a_time() -> None:
    schema = FeatureIndicatorPackNode.DEFINITION.config_schema
    root = build_node_config_help("feature.indicator_pack", schema, [])
    indicator_array = build_node_config_help("feature.indicator_pack", schema, ["indicators"])
    indicator_item = build_node_config_help("feature.indicator_pack", schema, ["indicators", 0])

    assert "indicators" in {item["key"] for item in root["children"]}
    assert indicator_array["children"] == [
        {
            "key": "<item>",
            "type": "object",
            "required": True,
            "description": "Array item.",
            "hasChildren": True,
        }
    ]
    assert {"id", "name", "outputs"} <= {item["key"] for item in indicator_item["children"]}
    assert not any("children" in item for item in indicator_item["children"])


def test_formula_contract_is_explicitly_causal_and_executable() -> None:
    contract = get_formula_feature_dsl_contract()

    assert contract["schemaVersion"] == "formula_feature_expression.v1"
    assert {"open", "high", "low", "close", "volume"} <= set(contract["rawFields"])
    assert contract["historySyntax"] == "feature[-N]"
    assert {item["name"] for item in contract["functions"]} == {
        "min",
        "max",
        "abs",
        "clamp",
        "highest",
        "lowest",
    }
