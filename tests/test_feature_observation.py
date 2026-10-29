import asyncio
import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ati_shared_sdk.common.historical_runtime.feature_observation import (
    FeatureObservation, observe_prefix, persist_feature_observation,
)
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace, trace_scope
from test_stateful_feature_warmup import graph, rows, output, prime
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def test_real_kernel_prefix_pages_have_exact_rows_no_carry_double_count(monkeypatch):
    from ati_shared_sdk.common.historical_runtime import stateful_warmup
    monkeypatch.setattr(stateful_warmup, "_WARMUP_PAGE_ROWS", 3)
    data = rows(20)
    state = prime(StrategyStudioWorkflowEngine(), graph(), data, data[17]["timestamp"])
    for item in state.diagnostics()["prefixNodes"]:
        assert item["rowCount"] == 17
        assert item["firstTimestamp"] == data[0]["timestamp"]
        assert item["lastTimestamp"] == data[16]["timestamp"]
    assert not state.diagnostics()["prefixNodesTruncated"]


def test_causal_no_history_and_missing_are_not_zero_evidence():
    state = prime(StrategyStudioWorkflowEngine(), graph(), rows(4), rows(4)[0]["timestamp"])
    assert state.diagnostics()["prefixNodes"] == []
    observer = FeatureObservation()
    row = {"timestamp": "2026-01-01T12:00:00Z", "regimeReady": False}
    observer.observe("node", row, ["ready", "missing"], scoring_bar={"timestamp": "2026-01-01T12:05:00Z"})
    item = observer.diagnostics()["nodes"][0]
    assert item["firstScoredState"] == {"observedRthDays": None, "regimeReady": False}
    assert item["firstScoredTimestamp"] != item["firstFeatureTimestamp"]
    assert all(g["nullCount"] == 1 and g["falseCount"] == 0 for g in item["gates"])


def test_scoring_counts_and_trace_are_passive_bounded_and_not_computation_calls():
    observer = FeatureObservation()
    original = [{"timestamp": "2026-01-01T12:00:00Z", "observedRthDays": 55.0,
                 "regimeReady": True, "gate": value, "secret": "never retain"}
                for value in (None, False, True, 1)]
    frozen = copy.deepcopy(original)
    for row in original:
        observer.observe("regime", row, ["gate"], scoring_bar=row)
    assert original == frozen
    item = observer.diagnostics()["nodes"][0]
    assert item["firstScoredState"] == {"observedRthDays": 55, "regimeReady": True}
    assert item["gates"] == [{"name": "gate", "trueCount": 1, "falseCount": 1, "nullCount": 1, "otherCount": 1}]
    session = SimpleNamespace(stateful_workflow=SimpleNamespace(feature_observation=observer, state_machine_warmup={}))
    owner = SimpleNamespace(_append_log=AsyncMock())
    trace = NativeExecutionTrace("sbt_test")
    with trace_scope(trace):
        asyncio.run(persist_feature_observation(owner, "sbt_test", session, final_chunk=False))
        assert trace.events == []
        asyncio.run(persist_feature_observation(owner, "sbt_test", session, final_chunk=True))
    assert trace.counts == {"FEATURE_OBSERVATION": 3}
    assert not trace.computations
    assert "never retain" not in str(trace.snapshot())
    assert owner._append_log.call_count == 2
    item["gates"][0]["trueCount"] = 500
    assert observer.diagnostics()["nodes"][0]["gates"][0]["trueCount"] == 1


def test_trace_full_retains_independent_summary_log():
    observer = FeatureObservation()
    row = {"timestamp": "2026-01-01T12:00:00Z", "gate": False}
    observer.observe("node", row, ["gate"], scoring_bar=row)
    owner = SimpleNamespace(_append_log=AsyncMock())
    session = SimpleNamespace(stateful_workflow=SimpleNamespace(feature_observation=observer, state_machine_warmup={}))
    trace = NativeExecutionTrace("sbt_test", limit=1)
    trace.emit("SIGNAL", action="HOLD")
    with trace_scope(trace):
        asyncio.run(persist_feature_observation(owner, "sbt_test", session, final_chunk=True))
    assert trace.snapshot()["truncated"] is True
    summary = owner._append_log.call_args.args[3]["featureObservation"]
    assert summary["nodes"][0]["gates"][0]["falseCount"] == 1
    assert summary["finalChunk"] is True
