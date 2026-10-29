"""Frozen native provider: no serialized strategy input can assert capacity."""
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
from ati_shared_sdk.common.historical_runtime.entry_capacity import (
    EntryCapacityPosition, EntryCapacityScope, EntryCapacitySnapshot, ENTRY_CAPACITY_INPUT_KEY,
    apply_entry_capacity_gate, entry_capacity_feature_row, require_entry_capacity_snapshot,
)
from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition

STAMP = "2024-11-03T06:30:00+00:00"


def setup(*, maximum=2, pending=False):
    result = preview_rule_idea_template("rule.first_applied_entry_cycle", "1", dict(symbol="MNQ",
        timeframe="5m", timezone="America/New_York", lookbackBars=1, threshold=0., stopPoints=10., takeProfitRR=2.))
    workflow = StrategyStudioWorkflowDefinition.model_validate(result["definition"])
    scope = EntryCapacityScope("run", execution_feedback_workflow_hash(workflow), "a"*64,
        "MNQ", "5m", "b"*64, "c"*64)
    positions = tuple(EntryCapacityPosition(str(i), "MNQ", "long", 1., 20000.+i,
        "2024-11-03T06:20:00+00:00", "route", None, "signal") for i in range(1 if pending else 2))
    return workflow, EntryCapacitySnapshot(scope, STAMP, maximum, "long", positions,
        ("pending-entry",) if pending else (), ("pending-exit",))


@pytest.mark.parametrize("pending", [False,True])
def test_full_native_gate_preserves_opposite_exit_signal_and_blocks_same_direction_entry(pending):
    workflow,snapshot=setup(pending=pending)
    signals=[{"action":"BUY"},{"action":"SELL"},{"action":"EXIT_LONG"},{"action":"HOLD"}]
    evaluation=SimpleNamespace(signals=signals,runtime_signals=signals,latest_signal=signals[-1],rule_traces={})
    # The evaluation is a frozen dataclass in the real engine. Use its protocol.
    from dataclasses import make_dataclass
    Result=make_dataclass("Result",["signals","runtime_signals","latest_signal","rule_traces"])
    output=apply_entry_capacity_gate(Result(**vars(evaluation)),workflow=workflow,
        inputs={ENTRY_CAPACITY_INPUT_KEY:snapshot,"bar":{"timestamp":STAMP}},runtime_mode="backtest")
    assert [row["action"] for row in output.signals]==["SELL","EXIT_LONG","HOLD"]
    assert output.rule_traces["executionGate"]["occupiedEntries"]==2
    assert signals[0]=={"action":"BUY"}


@pytest.mark.parametrize("failure", ["serialized","scope","clock","live","paper"])
def test_missing_or_wrong_native_provider_fails_closed(failure):
    workflow,snapshot=setup()
    if failure=="serialized": snapshot={"occupiedEntries":0}
    if failure=="scope": snapshot=replace(snapshot,scope=replace(snapshot.scope,workflow_hash="d"*64))
    if failure=="clock": snapshot=replace(snapshot,timestamp="2024-11-03T05:30:00+00:00")
    with pytest.raises(ValueError,match="entry_capacity_"):
        require_entry_capacity_snapshot(snapshot,workflow_hash=execution_feedback_workflow_hash(workflow),
            symbol="MNQ",timeframe="5m",timestamp=STAMP,
            runtime_mode=failure if failure in {"live","paper"} else "backtest")


def test_state_machine_capacity_features_report_actual_lots_and_dst_clock():
    _,snapshot=setup(maximum=5,pending=True)
    row=entry_capacity_feature_row(snapshot,timezone="America/New_York")
    assert row["executionQuantity"]==1 and not row["executionIsFlat"]
    assert row["executionOpenEntryCount"]==1 and row["executionPendingEntryCount"]==1
    assert row["executionPendingExitCount"]==1
    assert row["executionOccupiedEntries"]==2 and row["executionEntryCapacityAvailable"] is True
    assert row["executionLocalDate"]=="2024-11-03" and row["executionBarStartTime"]=="01:30:00"
    assert row["executionTimestampEpoch"]==datetime.fromisoformat(STAMP).timestamp()
