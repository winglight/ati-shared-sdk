from __future__ import annotations

import asyncio
import copy

from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


_SIGNAL_SOURCE = """
def generate_signal(inputs, config, helpers):
    return {
        "action": config["action"],
        "side": "long" if config["action"] == "BUY" else "short",
        "intent": "OPEN",
        "signalRole": "ENTRY",
        "symbol": "TEST",
        "timestamp": "2026-08-03T00:00:00Z",
        "reason": config["routeName"],
    }
"""


def _workflow(*, selected_account: str = "select-a") -> StrategyStudioWorkflowDefinition:
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "conditional-router-test",
            "name": "Conditional Router Test",
            "workflowConfig": {
                "runtimeMode": "research",
                "stateful": True,
                "evaluationMode": "stateful_bar",
                "conditionalRoutingEnabled": True,
            },
            "executionProfile": {"mode": "research", "symbol": "TEST", "timeframe": "1m"},
            "universeSpec": {"symbols": ["TEST"], "primaryTimeframe": "1m"},
            "dataSubscriptionSpec": {"subscriptions": []},
            "runtimeSpecs": {
                "riskSpec": {"enabled": True},
                "eeSpec": {"enabled": True},
                "orderSpec": {"defaults": {"orderType": "MKT"}},
            },
            "nodes": [
                {
                    "nodeId": "route-input",
                    "type": "source.account_positions",
                    "title": "Route input",
                    "config": {"accountId": selected_account},
                },
                {
                    "nodeId": "position",
                    "type": "source.position_context",
                    "title": "Position",
                    "config": {"symbol": "TEST"},
                },
                {
                    "nodeId": "router",
                    "type": "control.conditional_router",
                    "title": "Router",
                    "config": {
                        "version": "conditional_router.v1",
                        "selectionMode": "single_select",
                        "defaultRouteKey": "NO_ROUTE",
                        "routes": [
                            {
                                "routeKey": "A",
                                "priority": 100,
                                "when": {"path": "$.data.accountId", "operator": "equals", "value": "select-a"},
                            },
                            {
                                "routeKey": "B",
                                "priority": 50,
                                "when": {"path": "$.data.accountId", "operator": "equals", "value": "select-b"},
                            },
                        ],
                        "positionRouting": {
                            "ownership": "entry_fill_route",
                            "whileOpen": "pin_owner",
                            "onCandidateRouteChange": "notify_owner",
                        },
                    },
                },
                {
                    "nodeId": "branch-a",
                    "type": "decision.coded_signal",
                    "title": "A",
                    "config": {"sourceCode": _SIGNAL_SOURCE, "entryFunction": "generate_signal", "action": "BUY", "routeName": "A"},
                },
                {
                    "nodeId": "branch-b",
                    "type": "decision.coded_signal",
                    "title": "B",
                    "config": {"sourceCode": _SIGNAL_SOURCE, "entryFunction": "generate_signal", "action": "SELL", "routeName": "B"},
                },
                {
                    "nodeId": "merge",
                    "type": "decision.route_merge",
                    "title": "Merge",
                    "config": {"version": "route_merge.v1"},
                },
                {
                    "nodeId": "ownership",
                    "type": "control.position_ownership_gate",
                    "title": "Ownership",
                    "config": {"version": "position_ownership_gate.v1"},
                },
                {
                    "nodeId": "output",
                    "type": "execution.trade_signal_batch",
                    "title": "Output",
                    "config": {},
                },
            ],
            "edges": [
                {"fromNodeId": "route-input", "toNodeId": "router", "toInputKey": "context", "fromPath": "$"},
                {"fromNodeId": "position", "toNodeId": "router", "toInputKey": "position", "fromPath": "$"},
                {
                    "fromNodeId": "router",
                    "toNodeId": "branch-a",
                    "toInputKey": "context",
                    "fromPath": "$",
                    "when": {"path": "$.data.effectiveRouteKey", "operator": "equals", "value": "A"},
                },
                {
                    "fromNodeId": "router",
                    "toNodeId": "branch-b",
                    "toInputKey": "context",
                    "fromPath": "$",
                    "when": {"path": "$.data.effectiveRouteKey", "operator": "equals", "value": "B"},
                },
                {"fromNodeId": "branch-a", "toNodeId": "merge", "toInputKey": "decisions", "toInputAlias": "A", "fromPath": "$"},
                {"fromNodeId": "branch-b", "toNodeId": "merge", "toInputKey": "decisions", "toInputAlias": "B", "fromPath": "$"},
                {"fromNodeId": "router", "toNodeId": "merge", "toInputKey": "routeContext", "fromPath": "$"},
                {"fromNodeId": "merge", "toNodeId": "ownership", "toInputKey": "decision", "fromPath": "$"},
                {"fromNodeId": "position", "toNodeId": "ownership", "toInputKey": "position", "fromPath": "$"},
                {"fromNodeId": "router", "toNodeId": "ownership", "toInputKey": "routeContext", "fromPath": "$"},
                {"fromNodeId": "ownership", "toNodeId": "output", "toInputKey": "decision", "fromPath": "$"},
            ],
            "outputNodeId": "output",
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
        }
    )


def test_conditional_router_executes_only_selected_route() -> None:
    workflow = _workflow(selected_account="select-a")
    engine = StrategyStudioWorkflowEngine()

    run = asyncio.run(engine.run(workflow, inputs={"positionContext": {"symbol": "TEST", "isFlat": True}}))

    assert run.status == "completed"
    node_runs = {item.node_id: item for item in run.node_runs}
    assert node_runs["branch-a"].status == "completed"
    assert node_runs["branch-b"].status == "skipped"
    assert node_runs["branch-b"].metrics["skipReason"] == "route_not_selected"
    assert run.output["latestSignal"]["action"] == "BUY"
    assert run.output["latestSignal"]["routeKey"] == "A"
    assert run.output["latestSignal"]["routeEpisodeId"]
    assert run.output["latestSignal"]["producerNodeId"] == "branch-a"


def test_entry_fill_route_requires_position_context_edge() -> None:
    payload = _workflow().model_dump(by_alias=True)
    payload["edges"] = [
        edge
        for edge in payload["edges"]
        if not (edge["toNodeId"] == "router" and edge["toInputKey"] == "position")
    ]
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(issue.code == "conditional_router_position_context_missing" for issue in issues)


def test_entry_fill_route_requires_matching_ownership_gate() -> None:
    payload = copy.deepcopy(_workflow().model_dump(by_alias=True))
    payload["edges"] = [
        edge
        for edge in payload["edges"]
        if not (edge["toNodeId"] == "ownership" and edge["toInputKey"] == "routeContext")
    ]
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(issue.code == "conditional_router_ownership_gate_missing" for issue in issues)


def test_conditional_router_pins_open_position_to_owner_route() -> None:
    workflow = _workflow(selected_account="select-b")
    engine = StrategyStudioWorkflowEngine()

    run = asyncio.run(
        engine.run(
            workflow,
            inputs={
                "positionContext": {
                    "symbol": "TEST",
                    "isFlat": False,
                    "side": "long",
                    "quantity": 1,
                    "ownerRouteKey": "A",
                    "entryRouteEpisodeId": "route-entry-a",
                }
            },
        )
    )

    assert run.status == "completed"
    node_runs = {item.node_id: item for item in run.node_runs}
    assert node_runs["branch-a"].status == "completed"
    assert node_runs["branch-b"].status == "skipped"
    router = node_runs["router"].output["data"]
    assert router["candidateRouteKey"] == "B"
    assert router["effectiveRouteKey"] == "A"
    assert router["routeChanged"] is True
    # Branch A emits BUY while its long position is open; it is not an exit and is blocked.
    assert run.output["latestSignal"] is None


def test_conditional_edge_requires_explicit_workflow_capability() -> None:
    workflow = _workflow()
    workflow.workflow_config.conditional_routing_enabled = False

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(item.code == "conditional_routing_not_enabled" for item in issues)
