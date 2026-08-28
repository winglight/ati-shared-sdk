from __future__ import annotations

from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.semantic_capabilities import (
    SEMANTIC_CAPABILITY_SCHEMA_VERSION,
    semantic_capability_catalog,
    semantic_capabilities_for,
)


def test_core_semantic_capabilities_are_exposed_by_builtin_nodes() -> None:
    definitions = {
        item.node_type: item for item in StrategyStudioWorkflowEngine().list_node_definitions()
    }
    for node_type in (
        "source.market_bars",
        "feature.indicator_pack",
        "feature.row_merge",
        "feature.computation_transform",
        "feature.volume_profile",
        "feature.asof_join",
        "feature.multi_asset_align",
        "feature.rolling_statistics",
        "feature.state_machine",
        "feature.market_regime_classifier",
        "decision.signal_rule_engine",
        "control.conditional_router",
        "decision.route_merge",
        "execution.trade_signal_batch",
    ):
        assert definitions[node_type].semantic_capabilities == semantic_capabilities_for(node_type)


def test_asof_is_strictly_closed_context_broadcast() -> None:
    capability = semantic_capabilities_for("feature.asof_join")[0]

    assert capability["behaviorModes"] == ["backward_asof", "closed_context_broadcast"]
    assert capability["inputs"]["contextFeatures"]["clockRoles"] == ["context"]
    assert {"intrabar_detail", "execution_resolution", "aggregation", "same_clock_merge"} <= set(
        capability["exclusions"]
    )


def test_volume_profile_owns_many_detail_rows_to_one_anchor_row() -> None:
    capability = semantic_capabilities_for("feature.volume_profile")[0]

    assert capability["inputs"]["distributionBars"]["clockRoles"] == ["intrabar_detail"]
    assert capability["inputs"]["distributionBars"]["cardinality"] == "zero_or_one_series"
    assert "many_detail_rows_to_one_anchor_row" in capability["guarantees"]
    assert "asof_pre_alignment" in capability["exclusions"]


def test_volume_profile_registry_distinguishes_price_grid_from_bar_input_precision() -> None:
    definition = next(
        item
        for item in StrategyStudioWorkflowEngine().list_node_definitions()
        if item.node_type == "feature.volume_profile"
    )
    fields = {item["name"]: item for item in definition.ui_schema["fields"]}

    assert definition.config_schema["properties"]["priceBinning"]["properties"]["mode"]["const"] == "ticks"
    assert fields["priceBinning.mode"]["readOnly"] is True
    assert "not tick market data" in fields["priceBinning.mode"]["description"]
    assert "lower-timeframe bars" in definition.description


def test_classifier_and_vote_gate_have_non_overlapping_semantics() -> None:
    classifier = semantic_capabilities_for("feature.market_regime_classifier")[0]
    gate = semantic_capabilities_for("decision.signal_rule_engine")[0]

    assert classifier["behaviorModes"] == ["market_regime_two_axis"]
    assert "custom_k_of_n_vote" in classifier["exclusions"]
    assert "entry_gate" in gate["behaviorModes"]
    assert "k_of_n" in gate["behaviorModes"]
    assert "labeled_classifier" in gate["exclusions"]


def test_capability_catalog_is_versioned_and_returns_isolated_copies() -> None:
    first = semantic_capability_catalog()
    second = semantic_capability_catalog()

    assert first["schemaVersion"] == SEMANTIC_CAPABILITY_SCHEMA_VERSION
    assert first["compatibleVersions"] == [
        "semantic_binding_plan.v1",
        "semantic_binding_plan.v2",
    ]
    first["nodes"]["feature.indicator_pack"][0]["priority"] = -1
    assert second["nodes"]["feature.indicator_pack"][0]["priority"] == 100
