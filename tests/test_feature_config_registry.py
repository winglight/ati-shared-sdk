from ati_shared_sdk.common.workflow_runtime.builtin_nodes import (
    DecisionSignalRuleEngineNode,
    FeatureIndicatorPackNode,
)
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
    assert indicator_item["properties"]["priceSource"]["enum"] == ["hlc3", "close"]
    assert indicator_item["properties"]["params"]["properties"]["source"]["enum"] == ["hlc3", "close"]
    assert configured_feature_item["required"] == ["type"]
    assert configured_feature_item["not"] == {"required": ["name"]}
    feature_properties = configured_feature_item["properties"]
    assert feature_properties["inputs"]["properties"]["source"]["enum"] == ["close", "hlc3"]
    assert feature_properties["params"]["properties"]["length"]["type"] == "integer"
    assert feature_properties["removeTakenPools"]["type"] == "boolean"
    assert feature_properties["thrBase"]["type"] == "number"
    session_timezone = next(
        field
        for field in FeatureIndicatorPackNode.DEFINITION.ui_schema["fields"]
        if field["name"] == "indicators.sessionTimezone"
    )
    assert session_timezone["component"] == "combobox"
    assert len(session_timezone["options"]) > 10
    legacy_session_timezone = next(
        field
        for field in FeatureIndicatorPackNode.DEFINITION.ui_schema["fields"]
        if field["name"] == "indicators.params.sessionTimezone"
    )
    assert legacy_session_timezone["component"] == "combobox"
    assert len(legacy_session_timezone["options"]) > 10


def test_signal_rule_leaf_editor_contract_is_fully_typed() -> None:
    rule = DecisionSignalRuleEngineNode.DEFINITION.config_schema["properties"]["entryRules"]["items"]
    operand = rule["properties"]["left"]

    assert operand["properties"]["type"]["enum"] == ["feature", "bar", "constant", "parameter"]
    assert operand["properties"]["field"]["enum"] == [
        "open", "high", "low", "close", "volume", "timestamp", "time", "end", "start"
    ]
    assert operand["properties"]["value"]["type"] == ["number", "string", "boolean", "null"]
    assert rule["properties"]["operator"]["enum"]
    assert rule["properties"]["lookback"]["type"] == "integer"
    assert rule["properties"]["weight"]["type"] == "number"


def test_feature_and_signal_rule_schemas_have_no_untyped_editable_leaves() -> None:
    def untyped_leaves(schema: object, path: str) -> list[str]:
        if not isinstance(schema, dict):
            return []
        children: list[tuple[str, object]] = []
        if isinstance(schema.get("properties"), dict):
            children.extend((f"{path}.{key}", value) for key, value in schema["properties"].items())
        if isinstance(schema.get("items"), dict):
            children.append((f"{path}[]", schema["items"]))
        if isinstance(schema.get("additionalProperties"), dict):
            children.append((f"{path}.*", schema["additionalProperties"]))
        if children:
            return [leaf for child_path, child in children for leaf in untyped_leaves(child, child_path)]
        return [] if {"type", "enum", "const", "oneOf", "anyOf"}.intersection(schema) else [path]

    for node in (FeatureIndicatorPackNode, DecisionSignalRuleEngineNode):
        assert untyped_leaves(node.DEFINITION.config_schema, "config") == []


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
