from __future__ import annotations

import asyncio
import copy

import pytest

from ati_shared_sdk.common.routing_lifecycle_fixture import (
    generic_routing_lifecycle_fixture_v1,
)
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
    engine = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process")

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


def test_internal_replay_uses_precomputed_prefix_without_events_or_revalidation() -> None:
    events: list[dict[str, object]] = []
    engine = StrategyStudioWorkflowEngine(
        coded_signal_execution_mode="in_process",
        event_emitter=events.append,
    )
    run = asyncio.run(
        engine.run(
            _workflow(selected_account="select-a"),
            inputs={"positionContext": {"symbol": "TEST", "isFlat": True}},
            validate_workflow=False,
            emit_events=False,
            trusted_internal_replay=True,
            precomputed_node_outputs={
                "route-input": {
                    "type": "market_snapshot",
                    "data": {"accountId": "select-b"},
                    "meta": {},
                    "trace": {},
                    "artifacts": {},
                    "stats": {},
                }
            },
        )
    )

    assert run.status == "completed"
    assert "route-input" not in {item.node_id for item in run.node_runs}
    assert run.output["latestSignal"]["routeKey"] == "B"
    assert events == []


def test_compact_internal_replay_retains_only_final_output() -> None:
    engine = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process")

    run = asyncio.run(
        engine.run(
            _workflow(selected_account="select-a"),
            inputs={"positionContext": {"symbol": "TEST", "isFlat": True}},
            trusted_internal_replay=True,
            compact_internal_replay=True,
        )
    )

    assert run.status == "completed"
    assert run.output["latestSignal"]["action"] == "BUY"
    for node_run in run.node_runs:
        if node_run.status == "completed":
            assert node_run.inputs == {}
            assert node_run.output is None


def test_compact_internal_replay_requires_trusted_caller() -> None:
    engine = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process")

    with pytest.raises(ValueError, match="requires trusted_internal_replay"):
        asyncio.run(
            engine.run(
                _workflow(selected_account="select-a"),
                inputs={"positionContext": {"symbol": "TEST", "isFlat": True}},
                compact_internal_replay=True,
            )
        )


def test_generic_routing_golden_sequence_has_unique_router_and_branch_outcomes() -> None:
    fixture = generic_routing_lifecycle_fixture_v1()
    engine = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process")

    for index, expected in enumerate(fixture["expected"]):
        workflow = _workflow(
            selected_account=f"select-{str(expected['candidateRouteKey']).lower()}"
        )
        owner = expected["positionOwnerRouteKey"]
        position_context = {
            "symbol": fixture["symbol"],
            "isFlat": owner is None,
            "quantity": 0 if owner is None else 1,
            "ownerRouteKey": owner,
            "entryRouteEpisodeId": None if owner is None else "episode-a",
        }
        run = asyncio.run(engine.run(workflow, inputs={"positionContext": position_context}))

        assert run.status == "completed", index
        node_runs = {item.node_id: item for item in run.node_runs}
        route = node_runs["router"].output["data"]
        assert route["candidateRouteKey"] == expected["candidateRouteKey"]
        assert route["effectiveRouteKey"] == expected["effectiveRouteKey"]
        assert node_runs[f"branch-{str(expected['executedBranch']).lower()}"].status == "completed"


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
    engine = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process")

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


def test_conditional_router_supports_four_configured_routes_without_fixed_branch_count() -> None:
    payload = copy.deepcopy(_workflow(selected_account="select-d").model_dump(by_alias=True))
    router = next(node for node in payload["nodes"] if node["nodeId"] == "router")
    merge_index = next(index for index, node in enumerate(payload["nodes"]) if node["nodeId"] == "merge")
    for route_key, priority in (("C", 25), ("D", 10)):
        router["config"]["routes"].append(
            {
                "routeKey": route_key,
                "priority": priority,
                "when": {
                    "path": "$.data.accountId",
                    "operator": "equals",
                    "value": f"select-{route_key.lower()}",
                },
            }
        )
        payload["nodes"].insert(
            merge_index,
            {
                "nodeId": f"branch-{route_key.lower()}",
                "type": "decision.coded_signal",
                "title": route_key,
                "config": {
                    "sourceCode": _SIGNAL_SOURCE,
                    "entryFunction": "generate_signal",
                    "action": "BUY",
                    "routeName": route_key,
                },
            },
        )
        merge_index += 1
        payload["edges"].extend(
            [
                {
                    "fromNodeId": "router",
                    "toNodeId": f"branch-{route_key.lower()}",
                    "toInputKey": "context",
                    "fromPath": "$",
                    "when": {
                        "path": "$.data.effectiveRouteKey",
                        "operator": "equals",
                        "value": route_key,
                    },
                },
                {
                    "fromNodeId": f"branch-{route_key.lower()}",
                    "toNodeId": "merge",
                    "toInputKey": "decisions",
                    "toInputAlias": route_key,
                    "fromPath": "$",
                },
            ]
        )
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)

    run = asyncio.run(
        StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process").run(
            workflow,
            inputs={"positionContext": {"symbol": "TEST", "isFlat": True}},
        )
    )

    assert run.status == "completed"
    branches = {
        item.node_id: item.status
        for item in run.node_runs
        if item.node_id.startswith("branch-")
    }
    assert branches["branch-d"] == "completed"
    assert list(branches.values()).count("completed") == 1
    assert list(branches.values()).count("skipped") == 3
    assert run.output["latestSignal"]["routeKey"] == "D"


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("unknown_path", "conditional_edge_path_invalid"),
        ("unknown_route", "conditional_router_edge_route_unknown"),
        ("missing_route_edge", "conditional_router_route_edge_missing"),
        ("missing_merge", "conditional_router_merge_invalid"),
    ],
)
def test_conditional_router_topology_validation_is_fail_closed(mutation: str, expected_code: str) -> None:
    payload = copy.deepcopy(_workflow().model_dump(by_alias=True))
    if mutation == "unknown_path":
        payload["edges"][2]["when"]["path"] = "$.data.unknownRouteField"
    elif mutation == "unknown_route":
        payload["edges"][2]["when"]["value"] = "UNKNOWN"
    elif mutation == "missing_route_edge":
        payload["edges"] = [
            edge
            for edge in payload["edges"]
            if not (edge["fromNodeId"] == "router" and edge["toNodeId"] == "branch-b")
        ]
    else:
        payload["edges"] = [
            edge
            for edge in payload["edges"]
            if not (edge["fromNodeId"] == "branch-b" and edge["toNodeId"] == "merge")
        ]
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)

    issues = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process").validate(workflow)

    assert any(item.code == expected_code for item in issues)


def test_conditional_branch_rejects_multiple_controlling_routers() -> None:
    payload = copy.deepcopy(_workflow().model_dump(by_alias=True))
    payload["nodes"].append(
        {
            "nodeId": "router-2",
            "type": "control.conditional_router",
            "title": "Router 2",
            "config": {
                "version": "conditional_router.v1",
                "selectionMode": "single_select",
                "defaultRouteKey": "NO_ROUTE",
                "routes": [
                    {
                        "routeKey": "A",
                        "priority": 1,
                        "when": {"path": "$.data.accountId", "operator": "equals", "value": "select-a"},
                    }
                ],
            },
        }
    )
    payload["edges"].extend(
        [
            {"fromNodeId": "route-input", "toNodeId": "router-2", "toInputKey": "context", "fromPath": "$"},
            {
                "fromNodeId": "router-2",
                "toNodeId": "branch-a",
                "toInputKey": "context",
                "fromPath": "$",
                "when": {"path": "$.data.effectiveRouteKey", "operator": "equals", "value": "A"},
            },
        ]
    )
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)

    issues = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process").validate(workflow)

    assert any(item.code == "conditional_branch_multiple_controllers" for item in issues)


def test_conditional_router_allows_generic_multi_symbol_universe() -> None:
    payload = copy.deepcopy(_workflow().model_dump(by_alias=True))
    payload["universeSpec"]["symbols"] = ["TEST", "OTHER"]
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)

    issues = StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process").validate(workflow)

    assert not any("symbol" in (item.code or "") and item.severity == "error" for item in issues)


def test_open_position_with_unresolved_owner_fails_closed_without_running_a_route() -> None:
    run = asyncio.run(
        StrategyStudioWorkflowEngine(coded_signal_execution_mode="in_process").run(
            _workflow(selected_account="select-b"),
            inputs={
                "positionContext": {
                    "symbol": "TEST",
                    "isFlat": False,
                    "side": "long",
                    "quantity": 1,
                }
            },
        )
    )

    assert run.status == "completed"
    node_runs = {item.node_id: item for item in run.node_runs}
    assert node_runs["branch-a"].status == "skipped"
    assert node_runs["branch-b"].status == "skipped"
    assert node_runs["router"].output["data"]["mode"] == "OWNER_UNRESOLVED"
    assert node_runs["router"].output["data"]["diagnostic"] == "position_owner_unresolved"
    assert run.output["latestSignal"] is None


def test_ownership_gate_rejects_non_hold_signal_without_complete_provenance() -> None:
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="control.position_ownership_gate",
            config={"version": "position_ownership_gate.v1"},
            resolved_inputs={
                "decision": {
                    "type": "decision_result",
                    "data": {"action": "BUY", "signalRole": "ENTRY", "routeKey": "A"},
                },
                "position": {"type": "position_context", "data": {"isFlat": True, "quantity": 0}},
                "routeContext": {"type": "route_context", "data": {"effectiveRouteKey": "A"}},
            },
        )
    )

    assert run.status == "failed"
    assert "producerNodeId" in str(run.error)
    assert "routeEpisodeId" in str(run.error)


@pytest.mark.parametrize("source", ["account_risk", "emergency_exit"])
def test_ownership_gate_allows_explicit_safety_exit_without_route_owner(source: str) -> None:
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="control.position_ownership_gate",
            config={"version": "position_ownership_gate.v1"},
            resolved_inputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "action": "SELL",
                        "intent": "CLOSE",
                        "signalRole": "EXIT",
                        "source": source,
                    },
                },
                "position": {
                    "type": "position_context",
                    "data": {"isFlat": False, "side": "long", "quantity": 1, "ownerRouteKey": "A"},
                },
                "routeContext": {"type": "route_context", "data": {"effectiveRouteKey": "A"}},
            },
        )
    )

    assert run.status == "completed"
    assert run.output["data"]["action"] == "SELL"
    assert run.output["data"]["ownershipGate"]["reason"] == f"safety_bypass:{source}"
