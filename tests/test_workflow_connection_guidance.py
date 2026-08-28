from __future__ import annotations

from ati_shared_sdk.common.workflow_runtime.node_integration_guides import (
    get_node_integration_guide,
)
from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowExecutionProfile,
    StrategyStudioWorkflowNode,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


def test_missing_required_input_explains_that_the_fix_is_a_graph_edge() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-missing-guardrail-features",
        name="Missing guardrail features",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="trend_guardrails",
                type="risk.trend_guardrails",
                title="Trend Guardrails",
                config={},
            )
        ],
        edges=[],
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)
    issue = next(
        item
        for item in issues
        if item.code == "workflow_required_input_missing"
        and "`features`" in item.message
    )

    assert issue.node_id == "trend_guardrails"
    assert issue.suggestion is not None
    assert "compatible upstream node" in issue.suggestion
    assert "graph edges, not node config" in issue.suggestion


def test_trend_guardrails_guide_uses_scalar_edges_with_multi_connection_cardinality() -> None:
    guide = get_node_integration_guide("risk.trend_guardrails")

    assert guide is not None
    assert "shared features port" in guide["summary"]
    assert any("Do not model an edge as feature_set[]" in step for step in guide["upstreamSteps"])
    assert any("not fields under config" in step for step in guide["upstreamSteps"])


def test_feature_composition_guides_share_strict_alias_and_namespace_contracts() -> None:
    merge = get_node_integration_guide("feature.row_merge")
    transform = get_node_integration_guide("feature.computation_transform")

    assert merge is not None
    assert transform is not None
    assert any("toInputAlias" in step for step in merge["upstreamSteps"])
    assert any("joinKeys=[symbol,timestamp]" in step for step in merge["upstreamSteps"])
    assert any(
        "timeframe, open, high, low, close, and volume" in step
        for step in merge["upstreamSteps"]
    )
    assert merge["downstreamIntegrations"][0]["requiredTargetConfigVersion"] == "computation_transform.v1"
    assert any("source.<field>" in step for step in transform["upstreamSteps"])
    assert any("rolling_in_range_ratio" in step for step in transform["upstreamSteps"])

    state_machine = get_node_integration_guide("feature.state_machine")
    assert state_machine is not None
    assert any(
        "symbol, timestamp, timeframe, open, high, low, close, and volume" in step
        for step in state_machine["upstreamSteps"]
    )


def test_trend_guardrails_accepts_higher_timeframe_features_without_primary_feature_edge() -> None:
    feature_nodes = [
        StrategyStudioWorkflowNode(
            nodeId=f"features_{timeframe}",
            type="feature.indicator_pack",
            title=f"Features {timeframe}",
            config={"timeframe": timeframe},
        )
        for timeframe in ("1h", "1d")
    ]
    guardrails = StrategyStudioWorkflowNode(
        nodeId="trend_guardrails",
        type="risk.trend_guardrails",
        title="Trend Guardrails",
        config={},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-guardrail-primary-timeframe",
        name="Guardrail primary timeframe",
        executionProfile=StrategyStudioWorkflowExecutionProfile(timeframe="5m"),
        nodes=[*feature_nodes, guardrails],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId=source.node_id,
                toNodeId=guardrails.node_id,
                toInputKey="features",
            )
            for source in feature_nodes
        ],
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)
    assert not any(item.code == "trend_guardrails_primary_features_missing" for item in issues)


def test_repeated_multi_asset_inputs_require_unique_stable_aliases() -> None:
    feature_nodes = [
        StrategyStudioWorkflowNode(
            nodeId=f"features_{symbol.lower()}",
            type="feature.indicator_pack",
            title=f"Features {symbol}",
            config={"symbol": symbol, "timeframe": "5m"},
        )
        for symbol in ("MNQ", "MES")
    ]
    guardrails = StrategyStudioWorkflowNode(
        nodeId="trend_guardrails",
        type="risk.trend_guardrails",
        title="Trend Guardrails",
        config={},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-u2a-stable-alias",
        name="U2A stable asset aliases",
        nodes=[*feature_nodes, guardrails],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId=source.node_id,
                toNodeId=guardrails.node_id,
                toInputKey="features",
                toInputAlias=alias,
            )
            for source, alias in zip(feature_nodes, ("mnq_primary", None), strict=True)
        ],
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)
    assert any(item.code == "workflow_input_alias_required" for item in issues)

    workflow.edges[1].to_input_alias = "mes_reference"
    issues = StrategyStudioWorkflowEngine().validate(workflow)
    assert not any(item.code in {"workflow_input_alias_required", "workflow_input_alias_duplicate"} for item in issues)


def test_reference_market_node_must_belong_to_universe_not_equal_primary_symbol() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-u2a-observation-universe",
        name="U2A observation universe",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        universeSpec={"symbols": ["MNQ", "MES"], "primaryTimeframe": "5m"},
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars_mnq",
                type="source.market_bars",
                title="MNQ Bars",
                config={"symbol": "MNQ", "timeframe": "5m"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_mes",
                type="source.market_bars",
                title="MES Bars",
                config={"symbol": "MES", "timeframe": "5m"},
            ),
        ],
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)
    assert not any(item.code == "workflow_observation_symbol_outside_universe" for item in issues)

    workflow.universe_spec.symbols = ["MNQ"]
    issues = StrategyStudioWorkflowEngine().validate(workflow)
    outside = [item for item in issues if item.code == "workflow_observation_symbol_outside_universe"]
    assert len(outside) == 1
    assert outside[0].node_id == "bars_mes"
