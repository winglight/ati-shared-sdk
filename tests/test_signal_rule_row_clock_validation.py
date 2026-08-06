from __future__ import annotations

from ati_shared_sdk.common.workflow_runtime.builtin_nodes import DecisionSignalRuleEngineNode
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.schemas import strategy_studio_node_input_contracts
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def test_signal_rule_engine_exposes_router_context_as_optional_control_input() -> None:
    definition = DecisionSignalRuleEngineNode.DEFINITION

    assert "routeContext" in definition.input_keys
    assert "routeContext" in definition.optional_input_keys
    contracts = strategy_studio_node_input_contracts(
        definition.node_type,
        definition.input_keys,
        definition.optional_input_keys,
    )
    assert contracts["routeContext"]["expectedObjectTypes"] == ["route_context"]
    assert contracts["routeContext"]["required"] is False


def test_signal_rule_v3_rejects_mixed_timeframe_feature_set_row_clocks() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "mixed-row-clock",
            "name": "Mixed Row Clock",
            "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "5m"},
            "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars-5m",
                    "type": "source.market_bars",
                    "title": "5m Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "bars-15m",
                    "type": "source.market_bars",
                    "title": "15m Bars",
                    "config": {"symbol": "MNQ", "timeframe": "15m"},
                },
                {
                    "nodeId": "entry-features",
                    "type": "feature.indicator_pack",
                    "title": "Entry Features",
                    "config": {"version": "indicator_pack.v2", "features": []},
                },
                {
                    "nodeId": "regime-features",
                    "type": "feature.indicator_pack",
                    "title": "Regime Features",
                    "config": {"version": "indicator_pack.v2", "features": []},
                },
                {
                    "nodeId": "signal",
                    "type": "decision.signal_rule_engine",
                    "title": "Signal",
                    "config": {
                        "version": "signal_rule_engine.dsl.v3",
                        "direction": "long_only",
                        "anchorInput": "entry",
                        "alignment": {"mode": "exact", "onMissing": "unknown"},
                        "featureSetCombine": {"entry": "all", "exit": "any"},
                        "unknownPolicy": "no_signal",
                        "featureSets": [
                            {
                                "inputAlias": "entry",
                                "entryCombine": "all",
                                "entryRules": [
                                    {
                                        "id": "entry-close",
                                        "side": "long",
                                        "left": {"type": "bar", "field": "close"},
                                        "operator": "gt",
                                        "right": {"type": "constant", "value": 0},
                                    }
                                ],
                                "exitRules": [],
                            },
                            {
                                "inputAlias": "regime",
                                "entryCombine": "all",
                                "entryRules": [
                                    {
                                        "id": "regime-close",
                                        "side": "long",
                                        "left": {"type": "bar", "field": "close"},
                                        "operator": "gt",
                                        "right": {"type": "constant", "value": 0},
                                    }
                                ],
                                "exitRules": [],
                            },
                        ],
                    },
                },
            ],
            "edges": [
                {
                    "fromNodeId": "bars-5m",
                    "toNodeId": "entry-features",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                },
                {
                    "fromNodeId": "bars-15m",
                    "toNodeId": "regime-features",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                },
                {
                    "fromNodeId": "entry-features",
                    "toNodeId": "signal",
                    "toInputKey": "features",
                    "toInputAlias": "entry",
                    "fromPath": "$",
                },
                {
                    "fromNodeId": "regime-features",
                    "toNodeId": "signal",
                    "toInputKey": "features",
                    "toInputAlias": "regime",
                    "fromPath": "$",
                },
            ],
            "outputNodeId": "signal",
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    mismatch = next(
        issue
        for issue in issues
        if issue.code == "signal_rule_v3_row_clock_mismatch"
    )
    assert mismatch.node_id == "signal"
    assert mismatch.path == "nodes[4].inputs.features.regime"
    assert "MNQ 15m" in mismatch.message
    assert "anchor `entry` uses MNQ 5m" in mismatch.message
