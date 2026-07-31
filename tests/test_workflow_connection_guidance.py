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


def test_trend_guardrails_requires_primary_timeframe_among_repeated_features() -> None:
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
    issue = next(item for item in issues if item.code == "trend_guardrails_primary_features_missing")

    assert issue.node_id == guardrails.node_id
    assert "primary timeframe `5m`" in issue.message
    assert issue.suggestion is not None
    assert "`5m` feature_set producer" in issue.suggestion


def test_trend_guardrails_resolves_primary_timeframe_through_upstream_feature_nodes() -> None:
    nodes = [
        StrategyStudioWorkflowNode(
            nodeId="bars_5m",
            type="source.market_bars",
            title="5m Bars",
            config={"timeframe": "5m"},
        ),
        StrategyStudioWorkflowNode(
            nodeId="features_5m",
            type="feature.indicator_pack",
            title="5m Features",
            config={},
        ),
        StrategyStudioWorkflowNode(
            nodeId="regime",
            type="feature.market_regime_classifier",
            title="Regime",
            config={},
        ),
        StrategyStudioWorkflowNode(
            nodeId="trend_guardrails",
            type="risk.trend_guardrails",
            title="Trend Guardrails",
            config={},
        ),
    ]
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-indirect-primary-timeframe",
        name="Indirect primary timeframe",
        executionProfile=StrategyStudioWorkflowExecutionProfile(timeframe="5m"),
        nodes=nodes,
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars_5m", toNodeId="features_5m", toInputKey="bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features_5m", toNodeId="regime", toInputKey="primary"),
            StrategyStudioWorkflowEdge(fromNodeId="regime", toNodeId="trend_guardrails", toInputKey="features"),
        ],
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert not any(item.code == "trend_guardrails_primary_features_missing" for item in issues)
