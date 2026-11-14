from copy import deepcopy

from ati_shared_sdk.common.workflow_runtime.builtin_nodes import (
    DecisionSignalRuleEngineNode,
    FeatureIndicatorPackNode,
    FeatureStateMachineNode,
)
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_contracts import ComputationConfigError
from ati_shared_sdk.common.workflow_runtime.feature_config_registry import (
    build_node_config_help,
    get_default_node_config_template,
    get_formula_computation_generation_contract,
    get_formula_feature_dsl_contract,
    list_node_config_template_summaries,
    list_indicator_definitions,
    validate_all_node_config_templates,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    _DerivedFeatureCompilationError,
    analyze_derived_feature_formula,
)
from ati_shared_sdk.common.workflow_runtime.signal_feature_contract import (
    migrate_indicator_pack_config_v1_to_v2,
)
import pytest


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


def test_state_machine_node_schema_exposes_the_closed_machine_and_transition_contract() -> None:
    schema = FeatureStateMachineNode.DEFINITION.config_schema["oneOf"][0]
    machine = schema["properties"]["machines"]["items"]
    transition = machine["properties"]["transitions"]["items"]

    assert machine["additionalProperties"] is False
    assert set(machine["properties"]) == {
        "id",
        "initialState",
        "variables",
        "stores",
        "transitions",
    }
    assert "states" not in machine["properties"]
    assert transition["additionalProperties"] is False
    assert transition["required"] == ["id", "from", "to", "when"]


def test_indicator_catalog_uses_one_canonical_feature_collection() -> None:
    definitions = list_indicator_definitions()
    names = {item["name"] for item in definitions}

    assert len(definitions) == 24
    assert {"ema", "atr", "session_vwap", "linear_regression", "weighted_quadratic_regression", "decimal_scale"} <= names
    assert {"rsi", "adx", "dmi", "lorentzian_classification", "pivot_high_low", "liquidity_sweep"} <= names
    assert {"sma", "wma", "macd", "bollinger_bands", "keltner_channels", "relative_volume"} <= names
    assert all(item["defaultOutputs"] for item in definitions)
    assert all(item["defaultConfig"] for item in definitions)
    assert {item["configCollection"] for item in definitions} == {"features"}
    assert all(item["defaultConfig"].get("type") == item["name"] for item in definitions)
    assert all(item["defaultConfig"].get("outputs") for item in definitions)
    for item in definitions:
        default_config = item["defaultConfig"]
        assert set(item["params"]) == set(default_config.get("params") or {})
        assert set(item["inputs"]) == set(default_config.get("inputs") or {})

    ema = next(item for item in definitions if item["name"] == "ema")
    atr = next(item for item in definitions if item["name"] == "atr")
    decimal_scale = next(item for item in definitions if item["name"] == "decimal_scale")
    assert set(ema["params"]) == {"length"}
    assert set(atr["params"]) == {"length"}
    assert decimal_scale["inputs"]["source"]["enum"] == ["open", "high", "low", "close", "volume"]

    dmi = next(item for item in definitions if item["name"] == "dmi")
    assert dmi["params"] == {
        "length": {"type": "integer", "minimum": 1, "default": 14},
        "smoothing": {"type": "integer", "minimum": 1, "default": 14},
    }
    assert dmi["defaultOutputs"] == ["plusDi", "minusDi", "adx"]


def test_indicator_pack_schema_uses_one_feature_discriminator() -> None:
    schema = FeatureIndicatorPackNode.DEFINITION.config_schema
    configured_feature_item = schema["properties"]["features"]["items"]

    assert "indicators" not in schema["properties"]
    assert "timeframe" not in schema["properties"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["version"]
    assert schema["properties"]["version"]["enum"] == ["indicator_pack.v2", "indicator_pack.v3"]
    assert "computations" in schema["properties"]
    assert configured_feature_item["required"] == ["type", "outputs"]
    assert configured_feature_item["not"] == {"required": ["name"]}
    feature_properties = configured_feature_item["properties"]
    assert feature_properties["inputs"]["properties"]["source"]["type"] == "string"
    assert "enum" not in feature_properties["inputs"]["properties"]["source"]
    assert feature_properties["params"]["properties"]["length"]["type"] == "integer"
    assert "dmi" in feature_properties["type"]["enum"]
    assert "bollinger_bands" in feature_properties["type"]["enum"]
    assert "keltner_channels" in feature_properties["type"]["enum"]
    assert "relative_volume" in feature_properties["type"]["enum"]
    assert feature_properties["params"]["properties"]["smoothing"]["type"] == "integer"
    assert feature_properties["params"]["properties"]["removeTakenPools"]["type"] == "boolean"
    assert feature_properties["params"]["properties"]["thrBase"]["type"] == "number"
    session_timezone = next(
        field
        for field in FeatureIndicatorPackNode.DEFINITION.ui_schema["fields"]
        if field["name"] == "features.params.sessionTimezone"
    )
    assert session_timezone["component"] == "combobox"
    assert len(session_timezone["options"]) > 10


def test_indicator_pack_v1_migration_is_explicit_and_canonical() -> None:
    migrated = migrate_indicator_pack_config_v1_to_v2({
        "indicators": [
            {
                "id": "session_vwap",
                "name": "session_vwap",
                "priceSource": "hlc3",
                "sessionTimezone": "America/New_York",
                "resetTime": "09:30:00",
                "outputs": ["vwap"],
            }
        ],
        "features": [{"type": "ATR", "length": 14, "outputs": ["atr"]}],
    })

    assert migrated["version"] == "indicator_pack.v2"
    assert "indicators" not in migrated
    assert migrated["features"] == [
        {"type": "atr", "outputs": ["atr"], "params": {"length": 14}},
        {
            "id": "session_vwap",
            "type": "session_vwap",
            "inputs": {"source": "hlc3"},
            "params": {"sessionTimezone": "America/New_York", "resetTime": "09:30:00"},
            "outputs": ["vwap"],
        },
    ]


def test_indicator_pack_v2_never_falls_back_to_retired_fields() -> None:
    with pytest.raises(ValueError, match="forbids config.indicators"):
        migrate_indicator_pack_config_v1_to_v2({
            "version": "indicator_pack.v2",
            "indicators": [],
            "features": [],
        })


def test_indicator_pack_migration_removes_node_owned_timeframe_override() -> None:
    migrated = migrate_indicator_pack_config_v1_to_v2({
        "version": "indicator_pack.v2",
        "timeframe": "1h",
        "features": [],
    })

    assert migrated == {"version": "indicator_pack.v2", "features": []}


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
    indicator_array = build_node_config_help("feature.indicator_pack", schema, ["features"])
    indicator_item = build_node_config_help("feature.indicator_pack", schema, ["features", 0])

    assert "features" in {item["key"] for item in root["children"]}
    assert "indicators" not in {item["key"] for item in root["children"]}
    assert indicator_array["children"] == [
        {
            "key": "<item>",
            "type": "object",
            "required": True,
            "description": "Array item.",
            "hasChildren": True,
        }
    ]
    assert {"id", "type", "inputs", "params", "outputs"} <= {item["key"] for item in indicator_item["children"]}
    assert not any("children" in item for item in indicator_item["children"])


def test_formula_contract_is_explicitly_causal_and_executable() -> None:
    contract = get_formula_feature_dsl_contract()

    assert contract["schemaVersion"] == "formula_feature_expression.v1"
    assert {"open", "high", "low", "close", "volume"} <= set(contract["rawFields"])
    assert contract["historySyntax"] == "feature[-N]"
    assert {item["name"] for item in contract["functions"]} == {
        "min",
        "max",
        "count_true",
        "abs",
        "ln",
        "log",
        "floor",
        "ceil",
        "clamp",
        "highest",
        "lowest",
        "rolling_sum",
        "rolling_mean",
        "rolling_std",
        "rolling_wma",
        "mean_by_session_time",
    }
    highest = next(item for item in contract["functions"] if item["name"] == "highest")
    lowest = next(item for item in contract["functions"] if item["name"] == "lowest")
    assert highest["signature"] == "highest(feature_name, positive_integer_literal)"
    assert "highest(high[-1], 5)" in highest["arguments"]
    assert lowest["signature"] == "lowest(feature_name, positive_integer_literal)"
    session_mean = next(item for item in contract["functions"] if item["name"] == "mean_by_session_time")
    assert session_mean["key"] == "mean_by_session_time"
    assert session_mean["resultType"] == "number"
    assert session_mean["signature"] == "mean_by_session_time(feature_name, positive_integer_literal)"
    assert {item["expression"] for item in contract["examples"]} >= {
        "highest(high, 5)[-1]",
        "lowest(low, 5)[-1]",
        "sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)",
    }


def test_formula_computation_generation_contract_uses_declared_input_scope() -> None:
    contract = get_formula_computation_generation_contract()

    assert contract["schemaVersion"] == "formula_computation_generation.v1"
    assert contract["expressionScope"]["allowedOperands"] == "input.<declaredInputName>"
    assert contract["expressionScope"]["historySyntax"] == "input.<declaredInputName>[-N]"
    assert contract["resultTypeRules"]["allowed"] == ["number", "boolean"]
    assert "never create an intermediate string-valued formula" in (
        contract["resultTypeRules"]["boolean"]
    )
    assert "barTime = input.time" in contract["resultTypeRules"]["stringInputs"]
    assert contract["invalidExamples"] == [
        {
            "reason": "The expression returns the string-valued bar.time input.",
            "inputs": {"time": {"type": "series", "ref": "bar.time"}},
            "expression": "input.time",
            "outputs": {"value": "barTime"},
        }
    ]
    assert contract["examples"][1]["expression"] == (
        "input.time >= '09:30:00' and input.time < '16:00:00'"
    )
    assert "limits.maxAstNodes" in contract["preflight"]
    assert "state machine" in contract["preflight"]
    assert "priceRsi" in contract["expressionScope"]["forbiddenOperands"][0]
    assert contract["examples"][0]["expression"] == (
        "input.close / input.close[-1] - 1"
    )
    assert contract["examples"][2]["expression"].startswith("(input.priceRsi")
    assert all(
        "bar." not in example["expression"] and "feature." not in example["expression"]
        for example in contract["examples"]
    )

    computation = {
        **contract["defaultInstance"],
        "inputs": contract["examples"][2]["inputs"],
        "parameters": {
            "language": "feature_formula.v2",
            "expression": contract["examples"][2]["expression"],
        },
    }
    # Replace earlier-computation refs with bars so this isolated contract test
    # exercises expression scope without needing unrelated producer fixtures.
    computation["inputs"] = {
        key: {"type": "series", "ref": "bar.close"}
        for key in computation["inputs"]
    }
    ComputationCompiler().compile(
        {"version": "indicator_pack.v3", "computations": [computation]}
    )

    invalid = deepcopy(computation)
    invalid["parameters"]["expression"] = "(priceRsi + returnRsi + percentRank) / 3"
    with pytest.raises(ComputationConfigError, match="Unknown feature `priceRsi`"):
        ComputationCompiler().compile(
            {"version": "indicator_pack.v3", "computations": [invalid]}
        )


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

