from ati_shared_sdk.common.workflow_runtime.builtin_nodes import FeatureIndicatorPackNode
from ati_shared_sdk.common.workflow_runtime.feature_config_registry import (
    build_node_config_help,
    get_default_node_config_template,
    get_formula_feature_dsl_contract,
    list_node_config_template_summaries,
    list_indicator_definitions,
    validate_all_node_config_templates,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    _DerivedFeatureCompilationError,
    analyze_derived_feature_formula,
)


def test_every_configurable_recommended_node_has_a_non_empty_default_config_template() -> None:
    validate_all_node_config_templates()
    for node_type in (
        "feature.indicator_pack",
        "feature.market_regime_classifier",
        "feature.asof_join",
        "feature.state_machine",
        "decision.signal_rule_engine",
        "risk.trend_guardrails",
        "risk.volatility_range_gate",
    ):
        template = get_default_node_config_template(node_type)
        assert template is not None
        assert template["recommended"] is True
        assert template["config"]
        assert list_node_config_template_summaries(node_type)


def test_indicator_catalog_covers_both_declarative_collections() -> None:
    definitions = list_indicator_definitions()
    names = {item["name"] for item in definitions}

    assert len(definitions) == 16
    assert {"ema", "atr", "session_vwap", "weighted_quadratic_regression"} <= names
    assert {"rsi", "adx", "lorentzian_classification", "ATR", "pivot_high_low", "liquidity_sweep"} <= names
    assert all(item["defaultOutputs"] for item in definitions)
    assert all(item["defaultConfig"] for item in definitions)
    assert {item["configCollection"] for item in definitions} == {"indicators", "features"}


def test_indicator_pack_schema_uses_distinct_collection_discriminators() -> None:
    schema = FeatureIndicatorPackNode.DEFINITION.config_schema
    indicator_item = schema["properties"]["indicators"]["items"]
    configured_feature_item = schema["properties"]["features"]["items"]

    assert indicator_item["required"] == ["name", "outputs"]
    assert indicator_item["not"] == {"required": ["type"]}
    assert indicator_item["properties"]["outputs"]["minItems"] == 1
    assert configured_feature_item["required"] == ["type"]
    assert configured_feature_item["not"] == {"required": ["name"]}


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


def test_formula_analysis_reports_dependencies_warmup_and_output_type() -> None:
    analysis = analyze_derived_feature_formula(
        {"derivedFeatures": {"range": "high - low"}},
        "breakout",
        "close[-1] >= highest(high, 20) and range > 0",
    )

    assert analysis == {
        "featureName": "breakout",
        "expression": "close[-1] >= highest(high, 20) and range > 0",
        "dependencies": ["close", "high", "range"],
        "derivedDependencies": ["range"],
        "minimumWarmupBars": 19,
        "requiredBars": 20,
        "outputType": "boolean",
    }


def test_formula_analysis_rejects_noncausal_or_unsupported_syntax() -> None:
    for expression, expected_code in (
        ("close[1]", "derived_feature_history_offset_invalid"),
        ("sum(close)", "derived_feature_expression_invalid"),
        ("close ** 2", "derived_feature_expression_invalid"),
    ):
        try:
            analyze_derived_feature_formula({}, "invalid", expression)
        except _DerivedFeatureCompilationError as exc:
            assert exc.code == expected_code
        else:
            raise AssertionError(f"{expression} should be rejected")
