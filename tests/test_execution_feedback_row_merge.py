"""Only direct execution-feedback merges project explicitly carried old context."""
from datetime import UTC, datetime, timedelta
import copy

import pytest

from ati_shared_sdk.common.execution_feedback import ExecutionFeedbackLedger, ExecutionFeedbackScope, execution_feedback_workflow_hash
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, WorkflowExecutionContext

ORIGIN = datetime(2026, 10, 19, 14, 30, tzinfo=UTC)


def counter_config(name):
    return {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"], "orderBy": "timestamp",
        "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
        "machines": [{"id": "counter", "initialState": "TRACK", "variables": {"n": {"type": "number", "initial": 0}},
                      "transitions": [{"id": "tick", "from": "*", "to": "TRACK", "when": "true", "set": {"n": "n+1"}}]}],
        "exports": {name: "machine.counter.variables.n"},
    }


def graph(*, actual_feedback=True):
    return StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "feedback-merge", "name": "Feedback merge",
        "executionProfile": {"mode": "backtest", "symbol": "QQQ", "timeframe": "5m"},
        "workflowConfig": {"stateful": True, "evaluationMode": "stateful_bar"},
        "nodes": [
            {"nodeId": "market", "type": "feature.indicator_pack", "title": "Market"},
            {"nodeId": "geometry", "type": "feature.state_machine", "title": "Geometry", "config": counter_config("geometryCount")},
            {"nodeId": "feedback", "type": "source.execution_feedback" if actual_feedback else "feature.indicator_pack", "title": "Feedback",
             "config": {"version": "execution_feedback.v1"} if actual_feedback else {}},
            {"nodeId": "merge", "type": "feature.row_merge", "title": "Merge", "config": {
                "version": "row_merge.v1", "primaryInputAlias": "geometry", "inputs": [
                    {"inputAlias": "geometry", "select": [{"field": name} for name in ("open", "high", "low", "close", "volume", "geometryCount")]},
                    {"inputAlias": "feedback", "select": [{"field": "entryFillRefs"}, {"field": "entryFillSequence"}]},
                ]}},
            {"nodeId": "usage", "type": "feature.state_machine", "title": "Usage", "config": counter_config("usageCount")},
        ],
        "edges": [
            {"fromNodeId": "market", "toNodeId": "geometry", "toInputKey": "features", "fromPath": "$"},
            {"fromNodeId": "geometry", "toNodeId": "merge", "toInputKey": "features", "toInputAlias": "geometry", "fromPath": "$"},
            {"fromNodeId": "feedback", "toNodeId": "merge", "toInputKey": "features", "toInputAlias": "feedback", "fromPath": "$"},
            {"fromNodeId": "merge", "toNodeId": "usage", "toInputKey": "features", "fromPath": "$"},
        ], "outputNodeId": "usage",
    })


def row(stamp, **kwargs):
    return {"symbol": "QQQ", "timestamp": stamp.isoformat(), "timeframe": "5m", "open": 10, "high": 11, "low": 9,
            "close": 10, "volume": 1, "geometryCount": 1, **kwargs}


def envelope(rows, *, count=None):
    return {"type": "feature_set", "data": {"featureRows": rows, "latest": rows[-1] if rows else None},
            "meta": {"incrementalReplayContextRows": count} if count is not None else {}}


def store_for(workflow):
    return ExecutionFeedbackLedger(ExecutionFeedbackScope("backtest", "run", execution_feedback_workflow_hash(workflow), "QQQ", "5m", "frozen-source"))


async def merge_once(geometry, *, feedback=None, actual_feedback=True):
    workflow = graph(actual_feedback=actual_feedback)
    snapshot = store_for(workflow).begin_bar(1, ORIGIN + timedelta(minutes=5))
    inputs = {"featuresByAlias": {"geometry": geometry, "feedback": feedback or snapshot.to_feature_set()}}
    context = WorkflowExecutionContext(workflow=workflow,
        inputs={"executionFeedbackSnapshot": snapshot, "bar": row(ORIGIN + timedelta(minutes=5))}, variables={})
    node = next(n for n in workflow.nodes if n.node_id == "merge")
    return await StrategyStudioWorkflowEngine()._execute_feature_row_merge(node, inputs, context)


@pytest.mark.asyncio
async def test_direct_merge_trims_only_annotated_context_and_resets_marker():
    source = envelope([row(ORIGIN), row(ORIGIN + timedelta(minutes=5))], count=1)
    original = copy.deepcopy(source)
    result = await merge_once(source)
    assert result["data"]["rows"] == 1
    assert result["data"]["latest"]["timestamp"] == (ORIGIN + timedelta(minutes=5)).isoformat()
    assert result["meta"]["incrementalReplayContextRows"] == 0
    assert source == original


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [True, -1, 2, 3, 1.0, "1"])
async def test_invalid_or_all_context_annotations_fail_closed(count):
    with pytest.raises(ValueError, match="context_invalid"):
        await merge_once(envelope([row(ORIGIN), row(ORIGIN + timedelta(minutes=5))], count=count))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"timestamp": (ORIGIN + timedelta(minutes=5)).isoformat()},
    {"timestamp": (ORIGIN + timedelta(minutes=10)).isoformat()},
    {"symbol": "SPY"}, {"timestamp": None}, {"timestamp": "2026-10-19T14:30:00"},
])
async def test_context_must_have_same_symbol_and_proven_older_clock(bad):
    with pytest.raises(ValueError, match="(context_clock_invalid|timestamp_invalid)"):
        await merge_once(envelope([row(ORIGIN, **bad), row(ORIGIN + timedelta(minutes=5))], count=1))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"timestamp": (ORIGIN + timedelta(minutes=10)).isoformat()},
    {"timestamp": ORIGIN.isoformat()}, {"symbol": "SPY"}, {"timestamp": None},
    {"timestamp": "2026-10-19T14:35:00"},
])
async def test_retained_current_row_must_match_verified_feedback_clock(bad):
    with pytest.raises(ValueError, match="(current_clock_mismatch|timestamp_invalid)"):
        await merge_once(envelope([row(ORIGIN), row(ORIGIN + timedelta(minutes=5), **bad)], count=1))


@pytest.mark.asyncio
async def test_unannotated_multirow_history_is_never_silently_cropped():
    with pytest.raises(RuntimeError, match="row_count_mismatch"):
        await merge_once(envelope([row(ORIGIN), row(ORIGIN + timedelta(minutes=5))]))


@pytest.mark.asyncio
async def test_payload_claiming_feedback_cannot_enable_projection_on_old_merge():
    with pytest.raises(RuntimeError, match="row_count_mismatch"):
        await merge_once(envelope([row(ORIGIN), row(ORIGIN + timedelta(minutes=5))], count=1), actual_feedback=False)


@pytest.mark.asyncio
async def test_existing_nonfeedback_merge_retains_both_rows_and_no_new_marker():
    source = envelope([row(ORIGIN), row(ORIGIN + timedelta(minutes=5))], count=1)
    feedback = envelope([row(ORIGIN, entryFillRefs=[], entryFillSequence=0),
                         row(ORIGIN + timedelta(minutes=5), entryFillRefs=[], entryFillSequence=0)])
    result = await merge_once(source, feedback=feedback, actual_feedback=False)
    assert len(result["data"]["featureRows"]) == 2
    assert "incrementalReplayContextRows" not in result["meta"]


@pytest.mark.asyncio
async def test_real_state_machine_feedback_merge_chain_advances_current_row_once():
    workflow = graph()
    engine, store = StrategyStudioWorkflowEngine(), store_for(workflow)
    checkpoints, previous = {}, {}
    for index in range(3):
        bar = row(ORIGIN + timedelta(minutes=5 * index))
        snapshot = store.begin_bar(index, bar["timestamp"])
        if index == 0:
            store.record_applied_entry("order", "stable-feature", 1, ORIGIN)
        run = await engine.run(workflow,
            inputs={"bar": bar, "executionFeedbackSnapshot": snapshot},
            variables={"__statefulIncrementalReplay__": True, "stateMachineCheckpoints": checkpoints,
                       "stateMachinePreviousRows": previous, "__executionFeedbackWorkflowHash__": store.scope.workflow_hash},
            precomputed_node_outputs={"market": envelope([bar])}, validate_workflow=False, trusted_internal_replay=True)
        assert run.status == "completed", run.error
        by_id = {item.node_id: item.output for item in run.node_runs}
        assert by_id["geometry"]["meta"]["incrementalReplayContextRows"] == (0 if index == 0 else 1)
        assert by_id["merge"]["meta"]["incrementalReplayContextRows"] == 0
        assert by_id["merge"]["data"]["rows"] == 1
        assert by_id["usage"]["stats"]["processedRows"] == 1
        assert by_id["usage"]["data"]["latest"]["usageCount"] == index + 1
        assert by_id["merge"]["data"]["latest"]["entryFillRefs"] == (["stable-feature"] if index == 1 else [])
        for node_id in ("geometry", "usage"):
            checkpoints[node_id] = by_id[node_id]["artifacts"]["stateMachineCheckpoints"]
            previous[node_id] = by_id[node_id]["data"]["latest"]
        store.commit_bar(index)
