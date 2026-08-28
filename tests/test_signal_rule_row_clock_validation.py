from __future__ import annotations

from types import SimpleNamespace

from ati_shared_sdk.common.workflow_runtime.builtin_nodes import DecisionSignalRuleEngineNode
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.schemas import strategy_studio_node_input_contracts
from ati_shared_sdk.common.workflow_runtime.signal_feature_contract import (
    available_signal_rule_features,
)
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

    mismatch = next(issue for issue in issues if issue.code == "signal_rule_v3_row_clock_mismatch")
    assert mismatch.node_id == "signal"
    assert mismatch.path == "nodes[4].inputs.features.regime"
    assert "MNQ 15m" in mismatch.message
    assert "anchor `entry` uses MNQ 5m" in mismatch.message


def test_state_machine_is_single_lossless_signal_feature_path() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "state-machine-signal-path",
            "name": "State Machine Signal Path",
            "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "5m"},
            "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": "5m"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {
                        "version": "indicator_pack.v2",
                        "features": [],
                        "derivedFeatures": {"supportTest": "close > close[-1]"},
                    },
                },
                {
                    "nodeId": "lifecycle",
                    "type": "feature.state_machine",
                    "title": "Lifecycle",
                    "config": {
                        "version": "feature_state_machine.v1",
                        "partitionBy": ["symbol"],
                        "orderBy": "timestamp",
                        "evaluation": {
                            "trigger": "bar_close",
                            "transitionPolicy": "first_match",
                            "assignments": "simultaneous",
                            "nullConditionPolicy": "false",
                        },
                        "machines": [
                            {
                                "id": "level",
                                "initialState": "eligible",
                                "variables": {},
                                "transitions": [
                                    {
                                        "id": "observe",
                                        "from": "eligible",
                                        "to": "eligible",
                                        "when": "supportTest",
                                    }
                                ],
                            }
                        ],
                        "exports": {"reactionEligible": "machine.level.state == 'eligible'"},
                    },
                },
                {
                    "nodeId": "signal",
                    "type": "decision.signal_rule_engine",
                    "title": "Signal",
                    "config": {
                        "version": "signal_rule_engine.dsl.v3",
                        "direction": "long_only",
                        "anchorInput": "entry",
                        "featureSets": [
                            {
                                "inputAlias": "entry",
                                "entryCombine": "all",
                                "entryRules": [
                                    {
                                        "id": "support-test",
                                        "side": "long",
                                        "left": {"type": "feature", "ref": "supportTest"},
                                        "operator": "is_true",
                                        "right": {"type": "constant", "value": True},
                                    },
                                    {
                                        "id": "episode-eligible",
                                        "side": "long",
                                        "left": {"type": "feature", "ref": "reactionEligible"},
                                        "operator": "is_true",
                                        "right": {"type": "constant", "value": True},
                                    },
                                ],
                                "exitCombine": "any",
                                "exitRules": [],
                            }
                        ],
                    },
                },
            ],
            "edges": [
                {
                    "fromNodeId": "bars",
                    "toNodeId": "features",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                },
                {
                    "fromNodeId": "features",
                    "toNodeId": "lifecycle",
                    "toInputKey": "features",
                    "fromPath": "$",
                },
                {
                    "fromNodeId": "lifecycle",
                    "toNodeId": "signal",
                    "toInputKey": "features",
                    "toInputAlias": "entry",
                    "fromPath": "$",
                },
            ],
            "outputNodeId": "signal",
        }
    )

    issue_codes = {issue.code for issue in StrategyStudioWorkflowEngine().validate(workflow)}

    assert "workflow_input_alias_duplicate" not in issue_codes
    assert "signal_rule_dsl_unknown_feature" not in issue_codes
    assert "signal_rule_v3_row_clock_mismatch" not in issue_codes


def test_signal_feature_contract_preserves_row_merge_projection_through_transform() -> None:
    def node(node_id: str, node_type: str, config: dict) -> SimpleNamespace:
        return SimpleNamespace(node_id=node_id, type=node_type, config=config, enabled=True)

    def edge(from_node_id: str, to_node_id: str, *, alias: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            from_node_id=from_node_id,
            to_node_id=to_node_id,
            to_input_key="features",
            to_input_alias=alias,
        )

    workflow = SimpleNamespace(
        nodes=[
            node(
                "lifecycle",
                "feature.state_machine",
                {"exports": {"triggerReady": "machine.setup.state == 'TRIGGERED'"}},
            ),
            node(
                "median",
                "feature.computation_transform",
                {
                    "computations": [
                        {"outputs": {"value": "medianVolume20"}},
                    ]
                },
            ),
            node(
                "merge",
                "feature.row_merge",
                {
                    "joinKeys": ["symbol", "timestamp"],
                    "inputs": [
                        {
                            "inputAlias": "lifecycle",
                            "select": [{"field": "triggerReady"}],
                        },
                        {
                            "inputAlias": "median",
                            "select": [{"field": "medianVolume20"}],
                        },
                    ],
                },
            ),
            node(
                "branch-transform",
                "feature.computation_transform",
                {
                    "computations": [
                        {"outputs": {"value": "entryPrice"}},
                    ]
                },
            ),
            node("signal", "decision.signal_rule_engine", {}),
        ],
        edges=[
            edge("lifecycle", "merge", alias="lifecycle"),
            edge("median", "merge", alias="median"),
            edge("merge", "branch-transform"),
            edge("branch-transform", "signal", alias="long"),
        ],
    )

    features = available_signal_rule_features(workflow, "signal")

    assert {"triggerReady", "medianVolume20", "entryPrice"} <= features
