"""Live cache admission must agree with the shared workflow source executor."""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.history_requirements import (
    HistoryCoveragePlanner, HistoryRequirement, SessionTimeHistoryWindow,
)
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.intraday_noise_area import KERNEL
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine, WorkflowExecutionContext,
)

NY = ZoneInfo("America/New_York")


def _workflow(lookback=50):
    return StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "mnq-noise-live-admission", "name": "MNQ noise live admission",
        "executionProfile": {"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
        "nodes": [
            {"nodeId": "bars", "type": "source.market_bars", "title": "MNQ 5m",
             "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": lookback}},
            {"nodeId": "noise", "type": "feature.indicator_pack", "title": "Noise",
             "config": {"version": "indicator_pack.v3", "computations": [{
                 "id": "noise", "kind": "indicator",
                 "implementation": {"name": "intraday_noise_area", "version": "1.0.0"},
                 "inputs": {name: {"type": "series", "ref": f"bar.{name}"}
                            for name in ("open", "close", "timestamp")},
                 "parameters": {p.name: p.default for p in KERNEL.definition.parameters},
                 "condition": {"type": "always"},
                 "outputs": {"upper": "noiseUpper", "lower": "noiseLower",
                             "averageMove": "noiseAverageMove", "sessionOpen": "noiseSessionOpen",
                             "previousClose": "noisePreviousClose"},
             }]}},
        ],
        "edges": [{"fromNodeId": "bars", "toNodeId": "noise", "toInputKey": "bars",
                   "fromPath": "$.data.bars"}],
        "outputNodeId": "noise",
    })


def _row(at):
    return {"timestamp": at.astimezone(UTC).isoformat(),
            "end": (at + timedelta(minutes=5)).astimezone(UTC).isoformat(),
            "is_closed": True, "symbol": "MNQ", "timeframe": "5m",
            "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000}


def _rows(at, count=50):
    return [_row(at - timedelta(minutes=5 * offset)) for offset in reversed(range(count))]


def _execute(rows, *, workflow=None, mode="realtime", event_at=None, engine=None):
    workflow = workflow or _workflow()
    context = WorkflowExecutionContext(
        workflow=workflow, inputs={"bars": rows},
        variables={"runtimeMode": mode, "triggerTimeframe": "5m",
                   "eventTimestamp": event_at or rows[-1]["end"]},
    )
    return asyncio.run((engine or StrategyStudioWorkflowEngine())._execute_market_bars(
        workflow.nodes[0], {}, context,
    ))


@pytest.mark.parametrize("clock", ["07:35", "16:05", "21:55"])
def test_live_source_admits_inactive_noise_session(clock):
    at = datetime.fromisoformat(f"2026-10-18T{clock}").replace(tzinfo=NY)
    rows = _rows(at)
    requirement = StrategyStudioWorkflowEngine()._required_history_for_node(_workflow(), "bars")
    assert not HistoryCoveragePlanner().evaluate(rows, requirement).ready
    assert HistoryCoveragePlanner().evaluate_live(rows, requirement).ready
    output = _execute(rows)
    assert output["source"] == "inline"
    assert output["bars"] == rows  # No destructive RTH filtering or workflow early return.
    assert output["requiredHistory"] == requirement.as_dict()


def test_production_8274_bar_sunday_error_reaches_downstream_noise_node():
    rows = _rows(datetime(2026, 10, 18, 21, 55, tzinfo=NY), 8274)
    workflow = _workflow(1000)
    run = asyncio.run(StrategyStudioWorkflowEngine().run(
        workflow, inputs={"bars": rows},
        variables={"runtimeMode": "realtime", "triggerTimeframe": "5m",
                   "eventTimestamp": rows[-1]["end"]}, emit_events=False,
    ))
    assert run.status == "completed", run.error
    assert [node.node_id for node in run.node_runs] == ["bars", "noise"]
    assert all(node.status == "completed" for node in run.node_runs)
    assert run.output["data"]["latest"]["noiseUpper"] is None
    assert run.output["data"]["latest"]["noiseLower"] is None


@pytest.mark.parametrize("clock", ["09:30", "16:00"])
def test_first_active_row_still_requires_fourteen_comparable_sessions(clock):
    rows = _rows(datetime.fromisoformat(f"2026-10-19T{clock}").replace(tzinfo=NY))
    with pytest.raises(RuntimeError, match="history_cache_not_ready.*'missing': 14"):
        _execute(rows)


def test_reused_engine_rechecks_after_inactive_to_active_transition():
    engine = StrategyStudioWorkflowEngine()
    rows = _rows(datetime(2026, 10, 19, 9, 25, tzinfo=NY))
    assert _execute(rows, engine=engine)["source"] == "inline"
    rows.append(_row(datetime(2026, 10, 19, 9, 30, tzinfo=NY)))
    with pytest.raises(RuntimeError, match="history_cache_not_ready"):
        _execute(rows, engine=engine)


def test_complete_active_history_remains_accepted():
    days = []
    day = datetime(2026, 10, 19, 9, 30, tzinfo=NY)
    while len(days) < 51:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    rows = [_row(day) for day in reversed(days)]
    assert _execute(rows)["bars"] == rows


@pytest.mark.parametrize("mode", ["research", "paper", "simulation"])
def test_nonrealtime_source_keeps_strict_calendar_admission(mode):
    rows = _rows(datetime(2026, 10, 18, 21, 55, tzinfo=NY))
    engine = StrategyStudioWorkflowEngine()
    async def empty_cache(**kwargs):
        return []
    engine._load_bars_from_local_cache = empty_cache
    with pytest.raises(RuntimeError, match="history_coverage_insufficient"):
        _execute(rows, mode=mode, engine=engine)


def test_backtest_preserves_raw_inline_rows_for_batch_admission():
    rows = _rows(datetime(2026, 10, 18, 21, 55, tzinfo=NY))
    assert _execute(rows, mode="backtest")["bars"] == rows


def test_inactive_feature_does_not_bypass_true_open_session_lag_or_cache_size():
    rows = _rows(datetime(2026, 10, 18, 21, 55, tzinfo=NY))
    with pytest.raises(RuntimeError, match="history_cache_not_ready"):
        _execute(rows, event_at="2026-10-19T02:15:00+00:00")
    with pytest.raises(RuntimeError, match="required 1000, got 50"):
        _execute(rows, workflow=_workflow(1000))


def test_unbounded_calendar_and_bar_warmup_remain_required(monkeypatch):
    engine = StrategyStudioWorkflowEngine()
    rows = _rows(datetime(2026, 10, 18, 21, 55, tzinfo=NY))
    bounded = engine._required_history_for_node(_workflow(), "bars").calendar_windows[0]
    requirement = HistoryRequirement(0, (bounded, SessionTimeHistoryWindow(14, "America/New_York", 5)))
    monkeypatch.setattr(engine, "_required_history_for_node", lambda *args: requirement)
    with pytest.raises(RuntimeError, match="history_cache_not_ready"):
        _execute(rows, engine=engine)
    requirement = HistoryRequirement(50, (bounded,))
    monkeypatch.setattr(engine, "_required_history_for_node", lambda *args: requirement)
    with pytest.raises(RuntimeError, match="history_cache_not_ready.*'type': 'bars'"):
        _execute(rows, engine=engine)


def test_inactive_noise_does_not_block_downstream_protective_exit():
    """Use the real EE node so inactive features cannot suppress position exits."""
    rows = _rows(datetime(2026, 10, 18, 21, 55, tzinfo=NY))
    payload = _workflow().model_dump(mode="json", by_alias=True)
    payload["nodes"].extend([
        {"nodeId": "position", "type": "source.position_context", "title": "Position",
         "config": {"symbol": "MNQ"}},
        {"nodeId": "protective-exit", "type": "exit.ee_rule", "title": "Hard stop",
         "config": {"ruleId": "protective-hard-stop", "layer": "risk",
                    "type": "hardStop", "params": {"mode": "fixed_points", "unit": "points", "value": 5}}},
    ])
    payload["edges"].extend([
        {"fromNodeId": "noise", "toNodeId": "protective-exit", "toInputKey": "market"},
        {"fromNodeId": "position", "toNodeId": "protective-exit", "toInputKey": "position"},
    ])
    payload["outputNodeId"] = "protective-exit"
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
    result = asyncio.run(StrategyStudioWorkflowEngine().run(
        workflow,
        inputs={"bars": rows, "position": {
            "symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 110,
        }},
        variables={"runtimeMode": "realtime", "triggerTimeframe": "5m",
                   "eventTimestamp": rows[-1]["end"]}, emit_events=False,
    ))
    assert result.status == "completed", result.error
    assert all(node.status == "completed" for node in result.node_runs)
    assert result.output["type"] == "exit_decision"
    assert result.output["data"]["action"]["type"] == "EXIT_POSITION"
    assert result.output["meta"]["ruleId"] == "protective-hard-stop"

