from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.historical_runtime import stateful_warmup
from ati_shared_sdk.common.historical_runtime.stateful_warmup import (
    StateMachineFeatureWarmup,
    prime_state_machine_features,
    supports_paged_state_machine_warmup,
)
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def graph():
    config = {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"], "orderBy": "timestamp",
        "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
        "windows": {"priorClose": "shift(close,1)"},
        "machines": [{"id": "counter", "initialState": "TRACK",
            "variables": {"n": {"type": "number", "initial": 0},
                          **{f"a{i}": {"type": "number", "initial": i} for i in range(252)}},
            "transitions": [{"id": "tick", "from": "*", "to": "TRACK", "when": "True",
                "set": {"n": "n+1", **{f"a{i}": f"a{i}+1" for i in range(252)}}}]}],
        "exports": {"count": "machine.counter.variables.n"},
    }
    return StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "continued-warmup", "name": "Continued warmup",
        "nodes": [{"nodeId": "prefix", "type": "feature.indicator_pack", "title": "Prefix"},
                  {"nodeId": "first", "type": "feature.state_machine", "title": "First", "config": config},
                  {"nodeId": "second", "type": "feature.state_machine", "title": "Second", "config": copy.deepcopy(config)}],
        "edges": [{"fromNodeId": "prefix", "toNodeId": "first", "toInputKey": "features", "fromPath": "$"},
                  {"fromNodeId": "first", "toNodeId": "second", "toInputKey": "features", "fromPath": "$"}],
        "outputNodeId": "second",
    })


def rows(n=8):
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    return [{"symbol": "MNQ", "timeframe": "30m", "timestamp": (start + timedelta(minutes=30*i)).isoformat(),
             "open": 100+i, "high": 102+i, "low": 99+i, "close": 101+i, "volume": 10, "is_closed": True}
            for i in range(n)]


def output(data):
    return {"data": {"featureRows": data, "latest": data[-1] if data else None, "rows": len(data)},
            "artifacts": {"bars": data}}


def prime(workflow, data, before, **kwargs):
    return asyncio.run(prime_state_machine_features(StrategyStudioWorkflowEngine(), workflow,
        precomputed_node_outputs={"prefix": output(data)}, before=before, **kwargs))


def batch(workflow, data, before, monkeypatch):
    with monkeypatch.context() as ordinary:
        ordinary.setattr(stateful_warmup, "_can_page_boundary", lambda *args: False)
        return prime(workflow, data, before)


def test_two_prefix_pages_equal_batch_without_mutating_initial_state(monkeypatch):
    monkeypatch.setattr(stateful_warmup, "_WARMUP_PAGE_ROWS", 2)
    workflow, data = graph(), rows(10)
    before = data[-1]["timestamp"]
    expected = batch(workflow, data, before, monkeypatch)
    initial = prime(workflow, data[:4], before, initial_state=StateMachineFeatureWarmup())
    snapshot = copy.deepcopy(initial)
    actual = prime(workflow, data[4:], before, initial_state=initial)
    assert actual == expected
    assert initial == snapshot
    assert actual.no_history_nodes == []
    assert actual.previous_rows["first"]["count"] == 9
    assert actual.checkpoints["first"]["MNQ"]["machines"]["counter"]["variables"]["a251"] == 260
    assert actual.checkpoints["first"] is not initial.checkpoints["first"]


def test_continuation_keeps_original_availability_cutoff(monkeypatch):
    workflow, data = graph(), rows()
    before = data[6]["timestamp"]
    late = (datetime.fromisoformat(before) + timedelta(minutes=1)).isoformat()
    data[1]["availableAt"] = before  # Late relative to its page, but available before scoring.
    data[2]["availableAt"] = late
    data[3]["revisionAvailableAt"] = late
    data[4]["availableAt"] = None
    data[5]["availableAt"] = before
    expected = batch(workflow, data, before, monkeypatch)
    initial = prime(workflow, data[:4], before, initial_state=StateMachineFeatureWarmup())
    actual = prime(workflow, data[4:], before, initial_state=initial)
    assert actual == expected
    assert actual.previous_rows["first"]["count"] == 3


def test_empty_pages_preserve_state_and_refresh_no_history_diagnostics():
    workflow, data = graph(), rows()
    before = data[4]["timestamp"]
    empty = prime(workflow, [], before, initial_state=StateMachineFeatureWarmup())
    assert empty.no_history_nodes == ["first", "second"]
    seeded = prime(workflow, data[:4], before, initial_state=empty)
    assert seeded.no_history_nodes == []
    snapshot = copy.deepcopy(seeded)
    actual = prime(workflow, data[4:], before, initial_state=seeded)
    assert actual == snapshot and seeded == snapshot
    actual.checkpoints["first"]["MNQ"]["machines"]["counter"]["variables"]["n"] = -1
    assert seeded == snapshot
    assert empty.no_history_nodes == ["first", "second"]


@pytest.mark.parametrize("unsupported", ["cache", "unbounded", "partition", "order", "position", "no_machines"])
def test_eligibility_and_continuation_reject_unproven_closures(unsupported):
    workflow, data = graph(), rows()
    if unsupported == "cache":
        workflow.nodes[1].config["useCache"] = True
    elif unsupported == "unbounded":
        workflow.nodes[1].config["exports"]["seen"] = "cumulative_count(close > 0)"
    elif unsupported == "partition":
        data[-1]["symbol"] = "OTHER"
    elif unsupported == "order":
        data = list(reversed(data))
    elif unsupported == "position":
        raw = workflow.model_dump(by_alias=True)
        raw["nodes"].append({"nodeId": "position", "type": "source.position_context", "title": "Position"})
        raw["edges"].append({"fromNodeId": "position", "toNodeId": "prefix", "toInputKey": "context", "fromPath": "$"})
        workflow = StrategyStudioWorkflowDefinition.model_validate(raw)
    else:
        workflow.nodes = workflow.nodes[:1]
        workflow.edges = []
    assert not supports_paged_state_machine_warmup(workflow, boundary_node_id="prefix", rows=data)
    with pytest.raises(ValueError, match="pageable single-boundary closure"):
        prime(workflow, data, rows()[-1]["timestamp"], initial_state=StateMachineFeatureWarmup())


def test_public_eligibility_is_read_only_and_requires_valid_global_clock():
    workflow, data = graph(), rows()
    original_workflow, original_data = workflow.model_dump(), copy.deepcopy(data)
    assert supports_paged_state_machine_warmup(workflow, boundary_node_id="prefix", rows=data)
    assert supports_paged_state_machine_warmup(workflow, boundary_node_id="prefix", rows=[])
    for invalid in (None, tuple(data), [None], [{**data[0], "timestamp": "invalid"}], data + [data[-1]]):
        assert not supports_paged_state_machine_warmup(workflow, boundary_node_id="prefix", rows=invalid)
    assert not supports_paged_state_machine_warmup(workflow, boundary_node_id="missing", rows=data)
    assert workflow.model_dump() == original_workflow and data == original_data


def test_partial_initial_state_is_rejected_and_failed_continuation_is_transactional():
    workflow, data = graph(), rows()
    before = data[-1]["timestamp"]
    initial = prime(workflow, data[:4], before)
    snapshot = copy.deepcopy(initial)
    with pytest.raises(ValueError, match="Duplicate or out-of-order"):
        prime(workflow, data[:4], before, initial_state=initial)
    assert initial == snapshot
    other_partition = [{**row, "symbol": "OTHER"} for row in data[4:]]
    with pytest.raises(ValueError, match="single matching partition"):
        prime(workflow, other_partition, before, initial_state=initial)
    assert initial == snapshot
    del initial.previous_rows["second"]
    with pytest.raises(ValueError, match="complete eligible closure"):
        prime(workflow, data[4:], before, initial_state=initial)


def test_multiple_boundaries_cannot_accept_initial_state_but_legacy_batch_still_runs():
    workflow, data = graph(), rows()
    raw = workflow.model_dump(by_alias=True)
    raw["nodes"].append({"nodeId": "other", "type": "feature.indicator_pack", "title": "Other"})
    raw["edges"][1]["fromNodeId"] = "other"
    workflow = StrategyStudioWorkflowDefinition.model_validate(raw)
    arguments = {"precomputed_node_outputs": {"prefix": output(data), "other": output(data)},
                 "before": data[-1]["timestamp"]}
    actual = asyncio.run(prime_state_machine_features(StrategyStudioWorkflowEngine(), workflow, **arguments))
    assert set(actual.checkpoints) == {"first", "second"}
    with pytest.raises(ValueError, match="pageable single-boundary closure"):
        asyncio.run(prime_state_machine_features(StrategyStudioWorkflowEngine(), workflow,
            **arguments, initial_state=StateMachineFeatureWarmup()))


def test_continuation_diagnostics_preserve_unprimed_dependency_nodes():
    workflow, data = graph(), rows()
    raw = workflow.model_dump(by_alias=True)
    raw["nodes"].append({"nodeId": "position", "type": "source.position_context", "title": "Position"})
    raw["edges"].append({"fromNodeId": "position", "toNodeId": "second", "toInputKey": "context", "fromPath": "$"})
    workflow = StrategyStudioWorkflowDefinition.model_validate(raw)
    initial = prime(workflow, data[:4], data[-1]["timestamp"], initial_state=StateMachineFeatureWarmup())
    actual = prime(workflow, data[4:], data[-1]["timestamp"], initial_state=initial)
    assert actual.unprimed_nodes == ["second"]
    assert actual.no_history_nodes == []
    assert set(actual.checkpoints) == {"first"}
