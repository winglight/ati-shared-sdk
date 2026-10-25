from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.historical_runtime.stateful_warmup import prime_state_machine_features
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def config(name="count"):
    return {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"], "orderBy": "timestamp",
        "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
        "machines": [{"id": "counter", "initialState": "TRACK", "variables": {"n": {"type": "number", "initial": 0}}, "transitions": [{"id": "tick", "from": "*", "to": "TRACK", "when": "true", "set": {"n": "n+1"}}]}],
        "exports": {name: "machine.counter.variables.n"},
    }


def graph(*, parallel=False):
    nodes = [{"nodeId": "prefix", "type": "feature.indicator_pack", "title": "Prefix"},
             {"nodeId": "first", "type": "feature.state_machine", "title": "First", "config": config("count")},
             {"nodeId": "second", "type": "feature.state_machine", "title": "Second", "config": config("count2")}]
    edges = [{"fromNodeId": "prefix", "toNodeId": "first", "toInputKey": "features", "fromPath": "$"},
             {"fromNodeId": "prefix" if parallel else "first", "toNodeId": "second", "toInputKey": "features", "fromPath": "$"}]
    return StrategyStudioWorkflowDefinition.model_validate({"workflowId": "warmup-test", "name": "Warmup test", "nodes": nodes, "edges": edges, "outputNodeId": "second"})


def rows(n=8):
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    return [{"symbol": "QQQ", "timeframe": "30m", "timestamp": (start+timedelta(minutes=30*i)).isoformat(), "open": 100, "high": 102, "low": 99, "close": 101, "volume": 10, "is_closed": True} for i in range(n)]


def output(data):
    return {"data": {"featureRows": data, "latest": data[-1] if data else None, "rows": len(data)}, "artifacts": {"bars": data}}


def prime(engine, workflow, data, before):
    return asyncio.run(prime_state_machine_features(engine, workflow, precomputed_node_outputs={"prefix": output(data)}, before=before, variables={"runtimeMode": "backtest"}))


@pytest.mark.parametrize("parallel", [False, True])
def test_warmup_checkpoint_equals_complete_prefix_and_incremental_tail(parallel):
    engine, workflow, data = StrategyStudioWorkflowEngine(), graph(parallel=parallel), rows()
    full = asyncio.run(engine.run(workflow, precomputed_node_outputs={"prefix": output(data)}, validate_workflow=False, emit_events=False, trusted_internal_replay=True))
    state = prime(engine, workflow, data, data[4]["timestamp"])
    assert state.previous_rows["first"]["count"] == 4
    assert state.previous_rows["second"]["count2"] == 4
    actual = {"first": [], "second": []}
    for index, row in enumerate(data[4:]):
        # JSON-compatible checkpoints and previous rows are the entire resume state.
        if index == 2:
            import json
            state.checkpoints = json.loads(json.dumps(state.checkpoints))
            state.previous_rows = json.loads(json.dumps(state.previous_rows))
        run = asyncio.run(engine.run(workflow, precomputed_node_outputs={"prefix": output([row])}, variables={"__statefulIncrementalReplay__": True, "stateMachineCheckpoints": state.checkpoints, "stateMachinePreviousRows": state.previous_rows}, validate_workflow=False, emit_events=False, trusted_internal_replay=True))
        assert run.status == "completed", run.error
        for node in run.node_runs:
            actual[node.node_id].append(node.output["data"]["latest"])
            state.checkpoints[node.node_id] = node.output["artifacts"]["stateMachineCheckpoints"]
            state.previous_rows[node.node_id] = node.output["data"]["latest"]
    for node in full.node_runs:
        assert actual[node.node_id] == node.output["data"]["featureRows"][4:]
        assert state.checkpoints[node.node_id] == node.output["artifacts"]["stateMachineCheckpoints"]


def test_scored_future_cannot_change_warmup_and_supplied_outputs_not_mutated():
    data = rows()
    original = copy.deepcopy(data)
    first = prime(StrategyStudioWorkflowEngine(), graph(), data, data[4]["timestamp"])
    assert data == original
    for row in data[4:]:
        row["close"] = 1_000_000
    second = prime(StrategyStudioWorkflowEngine(), graph(), data, data[4]["timestamp"])
    assert first == second


@pytest.mark.parametrize("change", [
    {"timeframe": "4h"},  # opened before cutoff, but still incomplete
    {"is_closed": False}, {"isClosed": False, "is_closed": False}, {"isClosed": False, "is_closed": True},
    {"availableAt": None}, {"availableAt": "2026-01-02T20:00:00Z"},
    {"revisionAvailableAt": "2026-01-02T20:00:00Z"},
])
def test_unclosed_or_unavailable_context_is_not_primed(change):
    data = rows(1)
    data[0].update(change)
    state = prime(StrategyStudioWorkflowEngine(), graph(), data, "2026-01-02T15:00:00Z")
    assert state.checkpoints == {}
    assert state.no_history_nodes == ["first", "second"]


@pytest.mark.parametrize("end_clock", [False, True])
def test_four_hour_context_requires_own_close_and_accepts_exact_boundary(end_clock):
    row = rows(1)[0]
    row.update(timeframe="4h", start="2026-01-02T10:30:00Z", end="2026-01-02T14:30:00Z", timestamp="2026-01-02T14:30:00Z" if end_clock else "2026-01-02T10:30:00Z", availableAt="2026-01-02T14:30:00Z", revisionAvailableAt=None)
    state = prime(StrategyStudioWorkflowEngine(), graph(), [row], "2026-01-02T14:30:00Z")
    assert state.previous_rows["first"]["count"] == 1
    assert prime(StrategyStudioWorkflowEngine(), graph(), [row], "2026-01-02T14:29:59Z").checkpoints == {}


def test_machine_without_history_waits_for_score_start():
    data = rows(1)
    state = prime(StrategyStudioWorkflowEngine(), graph(), data, data[0]["timestamp"])
    assert state.checkpoints == {}
    assert state.unprimed_nodes == []
    assert state.no_history_nodes == ["first", "second"]


def test_only_state_machines_execute_and_position_dependent_branch_is_explicit():
    workflow = graph(parallel=True)
    raw = workflow.model_dump(by_alias=True)
    raw["nodes"] += [{"nodeId": "position", "type": "source.position_context", "title": "Position"}, {"nodeId": "router", "type": "control.conditional_router", "title": "Router"}, {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Never executed"}]
    raw["edges"] += [{"fromNodeId": "position", "toNodeId": "router", "toInputKey": "positionContext", "fromPath": "$"}, {"fromNodeId": "router", "toNodeId": "first", "toInputKey": "route", "fromPath": "$"}]
    workflow = StrategyStudioWorkflowDefinition.model_validate(raw)
    engine = StrategyStudioWorkflowEngine()
    for kind in list(engine._executors):
        if kind != "feature.state_machine":
            async def forbidden(*_args):
                raise AssertionError("Warmup executed a non-state-machine node")
            engine._executors[kind] = forbidden
    state = prime(engine, workflow, rows(), rows()[4]["timestamp"])
    assert list(state.checkpoints) == ["second"]
    assert state.unprimed_nodes == ["first"]
    assert state.diagnostics()["policy"] == "market_feature_prefix.v1"


def test_invalid_feature_machine_fails_closed():
    workflow = graph()
    workflow.nodes[1].config["machines"][0]["transitions"][0]["set"]["n"] = "unknown_function(close)"
    with pytest.raises(ValueError, match="feature warmup failed"):
        prime(StrategyStudioWorkflowEngine(), workflow, rows(), rows()[4]["timestamp"])


def test_ambiguous_end_equals_first_scored_label_does_not_prime_score_bar():
    data = rows(2)
    for row in data:
        row["end"] = row["timestamp"]
    state = prime(StrategyStudioWorkflowEngine(), graph(), data, data[1]["timestamp"])
    assert state.previous_rows["first"]["count"] == 1


def test_missing_interval_cannot_borrow_primary_timeframe():
    data = rows(1)
    del data[0]["timeframe"]
    with pytest.raises(ValueError, match="timeframe"):
        prime(StrategyStudioWorkflowEngine(), graph(), data, "2026-01-02T15:00:00Z")


def test_precomputed_feature_cannot_hide_position_dependency():
    raw = graph().model_dump(by_alias=True)
    raw["nodes"].append({"nodeId": "position", "type": "source.position_context", "title": "Position"})
    raw["edges"].append({"fromNodeId": "position", "toNodeId": "prefix", "toInputKey": "context", "fromPath": "$"})
    state = prime(StrategyStudioWorkflowEngine(), StrategyStudioWorkflowDefinition.model_validate(raw), rows(), rows()[4]["timestamp"])
    assert state.checkpoints == {}
    assert state.unprimed_nodes == ["first", "second"]


@pytest.mark.parametrize("parallel", [False, True])
def test_native_position_contract_excludes_implicit_dependency_and_its_descendants(parallel):
    from ati_shared_sdk.common.historical_runtime.stateful_warmup import supports_paged_state_machine_warmup

    workflow = graph(parallel=parallel)
    workflow.nodes[1].config["executionPositionContext"] = "native_flat_pending.v1"
    data = rows()
    original = copy.deepcopy(workflow.model_dump())
    state = prime(StrategyStudioWorkflowEngine(), workflow, data, data[4]["timestamp"])
    expected = ["second"] if parallel else []
    assert sorted(state.checkpoints) == expected
    assert sorted(state.previous_rows) == expected
    assert state.unprimed_nodes == (["first"] if parallel else ["first", "second"])
    assert supports_paged_state_machine_warmup(workflow, boundary_node_id="prefix", rows=data) is parallel
    assert workflow.model_dump() == original
    if parallel:
        assert state.previous_rows["second"]["count2"] == 4


@pytest.mark.parametrize("quantity,pending_entry,pending_exit", [(0., None, None), (1., None, None), (0., "entry", None), (0., None, "exit")])
def test_unprimed_native_position_machine_uses_actual_scored_bar_owner(quantity, pending_entry, pending_exit):
    from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
    from ati_shared_sdk.common.execution_position_context import EXECUTION_POSITION_INPUT_KEY, ExecutionPositionContextSnapshot

    raw = graph().model_dump(by_alias=True)
    raw["workflowConfig"] = {"stateful": True, "evaluationMode": "stateful_bar"}
    raw["executionProfile"] = {"symbol": "QQQ", "timeframe": "30m"}
    raw["nodes"][1]["config"].update(executionPositionContext="native_flat_pending.v1")
    raw["nodes"][1]["config"]["exports"]["eligible"] = "executionIsFlat and not executionPendingEntry and not executionPendingExit"
    workflow = StrategyStudioWorkflowDefinition.model_validate(raw)
    data = rows()
    state = prime(StrategyStudioWorkflowEngine(), workflow, data, data[4]["timestamp"])
    assert state.checkpoints == {} and state.unprimed_nodes == ["first", "second"]
    row = data[4]
    snapshot = ExecutionPositionContextSnapshot(execution_feedback_workflow_hash(workflow), "QQQ", "30m",
        row["timestamp"], quantity, "long" if quantity else None, pending_entry, pending_exit)
    result = asyncio.run(StrategyStudioWorkflowEngine().run(workflow,
        inputs={"bar": row, EXECUTION_POSITION_INPUT_KEY: snapshot},
        precomputed_node_outputs={"prefix": output([row])},
        variables={"runtimeMode": "backtest", "symbol": "QQQ", "timeframe": "30m",
                   "__statefulIncrementalReplay__": True, "stateMachineCheckpoints": state.checkpoints,
                   "stateMachinePreviousRows": state.previous_rows},
        validate_workflow=False, emit_events=False, trusted_internal_replay=True))
    assert result.status == "completed", result.error
    actual = {node.node_id: node.output["data"]["latest"] for node in result.node_runs}
    assert actual["first"]["count"] == 1
    assert actual["first"]["eligible"] is (quantity == 0 and pending_entry is None and pending_exit is None)
    assert actual["second"]["count2"] == 1


@pytest.mark.parametrize("page_rows", [1, 2, 3])
@pytest.mark.parametrize("parallel", [False, True])
def test_small_pages_match_complete_scan_state_and_scored_tail(monkeypatch, page_rows, parallel):
    from ati_shared_sdk.common.historical_runtime import stateful_warmup
    monkeypatch.setattr(stateful_warmup, "_WARMUP_PAGE_ROWS", page_rows)
    test_warmup_checkpoint_equals_complete_prefix_and_incremental_tail(parallel)


def test_252_variable_history_survives_every_page_without_reinitializing_or_wide_output_retention(monkeypatch):
    import weakref
    from ati_shared_sdk.common.historical_runtime import stateful_warmup
    monkeypatch.setattr(stateful_warmup, "_WARMUP_PAGE_ROWS", 17)
    workflow=graph()
    machine=workflow.nodes[1].config["machines"][0]
    machine["variables"].update({f"a{i}": {"type":"number", "initial":i} for i in range(252)})
    machine["transitions"][0]["set"].update({f"a{i}": f"a{i}+1" for i in range(252)})
    data=rows(257)
    for row in data: row.update({f"wide{i}":i for i in range(80)})
    with monkeypatch.context() as baseline:
        baseline.setattr(stateful_warmup, "_can_page_boundary", lambda *a: False)
        expected=prime(StrategyStudioWorkflowEngine(),workflow,data,data[-1]["timestamp"])
    calls=[]; references=[]
    class RecordingEngine(StrategyStudioWorkflowEngine):
        async def run(self,*a,**kw):
            assert not any(ref() is not None for ref in references)
            page=kw["precomputed_node_outputs"]["prefix"]["data"]["featureRows"]
            assert len(page)<=17
            calls.append(len(page))
            run=await super().run(*a,**kw)
            references.append(weakref.ref(run))
            return run
    actual=prime(RecordingEngine(),workflow,data,data[-1]["timestamp"])
    assert actual==expected and sum(calls)==256 and len(calls)>1
    assert actual.checkpoints["first"]["QQQ"]["machines"]["counter"]["variables"]["a251"]==507
    assert not any(ref() is not None for ref in references)


def test_unordered_or_multiple_partition_rows_keep_original_batch_semantics(monkeypatch):
    from ati_shared_sdk.common.historical_runtime import stateful_warmup
    monkeypatch.setattr(stateful_warmup, "_WARMUP_PAGE_ROWS", 2)
    workflow=graph(); data=rows(12)
    for row in data[6:]: row["symbol"]="SPY"
    data=list(reversed(data))
    calls=[]
    class RecordingEngine(StrategyStudioWorkflowEngine):
        async def run(self,*a,**kw):
            calls.append(len(kw["precomputed_node_outputs"]["prefix"]["data"]["featureRows"]))
            return await super().run(*a,**kw)
    with pytest.raises(ValueError, match="feature warmup failed"):
        prime(RecordingEngine(),workflow,data,rows(13)[-1]["timestamp"])
    assert calls==[12]  # The original engine rejects this mixed-symbol frame.


def test_page_peak_memory_is_bounded_independently_of_wide_prefix_length(monkeypatch):
    import gc, tracemalloc
    from ati_shared_sdk.common.historical_runtime import stateful_warmup
    monkeypatch.setattr(stateful_warmup, "_WARMUP_PAGE_ROWS", 64)
    workflow=graph()
    peaks=[]
    for count in (256,2048):
        data=rows(count+1)
        for row in data: row.update({f"wide{i}":i for i in range(80)})
        gc.collect(); tracemalloc.start()
        result=prime(StrategyStudioWorkflowEngine(),workflow,data,data[-1]["timestamp"])
        peaks.append(tracemalloc.get_traced_memory()[1]); tracemalloc.stop()
        assert result.previous_rows["first"]["count"]==count
    assert max(peaks)<16*1024*1024
    assert peaks[1]<peaks[0]*2
