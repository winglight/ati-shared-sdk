from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.runtime_plan import (
    RuntimePlanCompilationError,
    compile_strategy_runtime_plan,
)
from ati_shared_sdk.common.strategy_semantics.price_distribution import PriceDistributionError
from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import (
    DEFAULT_SIGNAL_RULE_FEATURES,
    SignalRuleEngineDslError,
    evaluate_signal_rule_engine_feature_sets_vectorized,
)
from ati_shared_sdk.common.strategy_semantics.volume_profile import (
    VOLUME_PROFILE_DIAGNOSTICS,
    compile_volume_profile_config,
    evaluate_volume_profile,
)
from ati_shared_sdk.common.workflow_runtime.signal_feature_contract import (
    available_signal_rule_features,
    available_state_machine_features,
    declared_feature_output_fields,
)


def _profile_config() -> dict:
    return {
        "version": "volume_profile.v1",
        "distributionInputMode": "anchor_bars",
        "priceBinning": {
            "mode": "ticks",
            "tickSizeDecimal": "1",
            "ticksPerBin": 1,
            "alignment": "instrument_tick_grid",
            "levelPriceConvention": "bin_center",
            "offGridPricePolicy": "error",
        },
        "window": {
            "type": "rolling_bars",
            "bars": 2,
            "minimumPeriods": 2,
            "includeCurrentAnchorBar": False,
        },
        "allocation": {
            "mode": "close",
            "coveragePolicy": "require_complete",
            "minimumCoverageRatio": 1.0,
            "volumeReconciliationTolerancePct": 0.0,
        },
        "valueArea": {
            "enabled": True,
            "percentage": 0.7,
            "method": "contiguous_from_poc",
            "pocTieBreak": "closest_to_weighted_mean_then_lower",
            "expansionTieBreak": "include_both",
        },
        "outputs": ["poc"],
        "artifactPolicy": {"mode": "none"},
    }


def _rule(ref: str) -> dict:
    return {
        "id": ref,
        "left": {"type": "feature", "ref": ref},
        "operator": "eq",
        "right": {
            "type": "constant",
            "value": "APPROX_CLOSE" if ref == "profileQuality" else 1,
        },
    }


def _signal_config(refs: tuple[str, ...], version: str) -> dict:
    rules = [_rule(ref) for ref in refs]
    config = {"version": version, "direction": "long_only"}
    if version.endswith(".v3"):
        config.update({
            "anchorInput": "vp",
            "featureSets": [{"inputAlias": "vp", "entryRules": rules, "exitRules": []}],
        })
    else:
        config.update({"combine": "all", "entryRules": rules, "exitRules": []})
    return config


def _spec(refs: tuple[str, ...] = ("poc",), *, version: str = "signal_rule_engine.dsl.v3") -> dict:
    return {
        "metadata": {"workflowId": "vp-runtime-catalog", "name": "VP runtime catalog"},
        "stageGraphSpec": {
            "nodes": [
                {"nodeId": "profile", "type": "feature.volume_profile", "title": "Profile", "config": _profile_config()},
                {"nodeId": "signal", "type": "decision.signal_rule_engine", "title": "Signal", "config": _signal_config(refs, version)},
            ],
            "edges": [{
                "fromNodeId": "profile", "toNodeId": "signal", "toInputKey": "features",
                "toInputAlias": "vp", "fromPath": "$",
            }],
            "outputNodeId": "signal",
        },
    }


@pytest.mark.parametrize("version", ["signal_rule_engine.dsl.v2", "signal_rule_engine.dsl.v3"])
def test_runtime_catalog_matches_selected_native_profile_fields_during_warmup(version: str) -> None:
    refs = ("poc", *VOLUME_PROFILE_DIAGNOSTICS)
    plan = compile_strategy_runtime_plan(_spec(refs, version=version))
    assert plan.feature_catalog - DEFAULT_SIGNAL_RULE_FEATURES == set(refs)
    assert set(plan.compiled_signal_rules) == {"signal"}

    bars = [
        {
            "timestamp": f"2026-08-01T00:0{index}:00Z", "symbol": "TEST", "timeframe": "1m",
            "open": 100 + index, "high": 100 + index, "low": 100 + index,
            "close": 100 + index, "volume": 10, "is_closed": True,
        }
        for index in range(3)
    ]
    evaluation = evaluate_volume_profile(bars, None, compile_volume_profile_config(_profile_config()))
    assert [row["profileReady"] for row in evaluation.feature_rows] == [False, False, True]
    for row in evaluation.feature_rows:
        assert set(refs) <= row.keys()
        assert "vah" not in row


@pytest.mark.parametrize("version", ["signal_rule_engine.dsl.v2", "signal_rule_engine.dsl.v3"])
@pytest.mark.parametrize("ref", ["vah", "inventedProfileMetric"])
def test_runtime_catalog_rejects_unselected_and_unknown_profile_refs(version: str, ref: str) -> None:
    with pytest.raises(SignalRuleEngineDslError) as error:
        compile_strategy_runtime_plan(_spec((ref,), version=version))
    assert error.value.code == "signal_rule_dsl_unknown_feature"
    assert error.value.node_id == "signal"


@pytest.mark.parametrize("ref", ["poc", *VOLUME_PROFILE_DIAGNOSTICS])
@pytest.mark.parametrize("absent", [False, True])
def test_disabled_or_absent_profile_does_not_register_features(ref: str, absent: bool) -> None:
    spec = _spec((ref,))
    if absent:
        spec["stageGraphSpec"]["nodes"].pop(0)
        spec["stageGraphSpec"]["edges"] = []
    else:
        spec["stageGraphSpec"]["nodes"][0]["enabled"] = False
    with pytest.raises(SignalRuleEngineDslError) as error:
        compile_strategy_runtime_plan(spec)
    assert error.value.code == "signal_rule_dsl_unknown_feature"


@pytest.mark.parametrize("outputs", [["poc", "poc"], ["inventedProfileMetric"], ["profileReady"], []])
def test_profile_output_validation_is_preserved(outputs: list[str]) -> None:
    spec = _spec()
    spec["stageGraphSpec"]["nodes"][0]["config"]["outputs"] = outputs
    with pytest.raises(PriceDistributionError) as error:
        compile_strategy_runtime_plan(spec)
    assert error.value.code == "volume_profile_output_invalid"


def test_profile_catalog_is_independent_of_node_order_and_requires_capability() -> None:
    spec = _spec()
    capabilities = {"feature.volume_profile@volume_profile.v1", "decision.signal_rule_engine@signal_rule_engine.dsl.v3"}
    plan = compile_strategy_runtime_plan(spec, capabilities=capabilities)
    reversed_spec = deepcopy(spec)
    reversed_spec["stageGraphSpec"]["nodes"].reverse()
    assert compile_strategy_runtime_plan(reversed_spec, capabilities=capabilities).feature_catalog == plan.feature_catalog
    assert plan.capability_requirements == capabilities
    with pytest.raises(RuntimePlanCompilationError) as error:
        compile_strategy_runtime_plan(spec, capabilities=capabilities - {"feature.volume_profile@volume_profile.v1"})
    assert error.value.code == "workflow_runtime_capability_missing"
    assert "feature.volume_profile@volume_profile.v1" in str(error.value)


def _node(node_id: str, node_type: str, config: dict) -> SimpleNamespace:
    return SimpleNamespace(node_id=node_id, type=node_type, config=config, enabled=True)


def _edge(source: str, target: str, alias: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(from_node_id=source, to_node_id=target, to_input_key="features", to_input_alias=alias)


def test_profile_fields_survive_lossless_transforms_but_honor_merge_projection() -> None:
    workflow = SimpleNamespace(
        nodes=[
            _node("profile", "feature.volume_profile", _profile_config()),
            _node("transform", "feature.computation_transform", {"computations": [{"outputs": {"value": "derivedPoc"}}]}),
            _node("machine", "feature.state_machine", {"exports": {"ready": "machine.setup.state == 'READY'"}}),
            _node("signal", "decision.signal_rule_engine", {}),
        ],
        edges=[_edge("profile", "transform"), _edge("transform", "machine"), _edge("machine", "signal", "vp")],
    )
    emitted = {"poc", "derivedPoc", *VOLUME_PROFILE_DIAGNOSTICS}
    assert emitted <= declared_feature_output_fields(workflow, "transform")
    assert emitted <= available_state_machine_features(workflow, "machine")
    assert emitted | {"ready"} <= available_signal_rule_features(workflow, "signal")

    workflow.nodes.append(_node("merge", "feature.row_merge", {
        "joinKeys": ["symbol", "timestamp"],
        "inputs": [{"inputAlias": "vp", "select": [{"field": "poc", "as": "profilePoc"}]}],
    }))
    workflow.edges = [_edge("profile", "merge", "vp"), _edge("merge", "transform"), _edge("transform", "signal", "vp")]
    projected = declared_feature_output_fields(workflow, "transform")
    assert projected == {"symbol", "timestamp", "profilePoc", "derivedPoc"}
    signal_fields = available_signal_rule_features(workflow, "signal")
    assert {"profilePoc", "derivedPoc"} <= signal_fields
    assert not {"poc", *VOLUME_PROFILE_DIAGNOSTICS} & signal_fields


def test_global_profile_catalog_does_not_bypass_v3_alias_group_validation() -> None:
    spec = _spec(("profileReady",))
    config = spec["stageGraphSpec"]["nodes"][1]["config"]
    config["featureSets"] = [
        {"inputAlias": "vp", "entryRules": [_rule("profileReady")], "exitRules": []},
        {"inputAlias": "clock", "entryRules": [_rule("poc")], "exitRules": []},
    ]
    plan = compile_strategy_runtime_plan(spec)
    clock = {"timestamp": "2026-08-01T00:02:00Z", "symbol": "TEST", "timeframe": "1m", "close": 100}
    rows = {"vp": [{**clock, "poc": 100, "profileReady": True}], "clock": [clock]}
    with pytest.raises(SignalRuleEngineDslError) as error:
        evaluate_signal_rule_engine_feature_sets_vectorized(
            rows, [], config, symbol="TEST", timeframe="1m", compiled=plan.compiled_signal_rules["signal"],
        )
    assert error.value.code == "signal_rule_dsl_unknown_feature"
    assert "featureSets[1]" in error.value.path

    config["featureSets"] = [{
        "inputAliases": ["vp", "clock"], "entryRules": [_rule("profileReady"), _rule("poc")], "exitRules": [],
    }]
    grouped_plan = compile_strategy_runtime_plan(spec)
    result = evaluate_signal_rule_engine_feature_sets_vectorized(
        rows, [], config, symbol="TEST", timeframe="1m", compiled=grouped_plan.compiled_signal_rules["signal"],
    )
    assert result.stats["bars"] == 1


def test_profile_discovery_does_not_bypass_causal_asof_validation() -> None:
    spec = _spec()
    spec["stageGraphSpec"]["nodes"].append({
        "nodeId": "future", "type": "feature.asof_join", "title": "Future reference",
        "config": {"version": "feature_asof_join.v1", "direction": "forward", "requireClosed": True},
    })
    with pytest.raises(RuntimePlanCompilationError) as error:
        compile_strategy_runtime_plan(spec)
    assert error.value.code == "workflow_future_reference_detected"
