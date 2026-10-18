"""Noise-area warmup is prior exchange-local sessions, never a bar estimate."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.intraday_noise_area import KERNEL
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def _parameters(**overrides):
    return {**{item.name: item.default for item in KERNEL.definition.parameters}, **overrides}


def _config(**overrides):
    return {
        "version": "indicator_pack.v3",
        "computations": [{
            "id": "noise", "kind": "indicator",
            "implementation": {"name": "intraday_noise_area", "version": "1.0.0"},
            "inputs": {name: {"type": "series", "ref": f"bar.{name}"}
                       for name in ("open", "close", "timestamp")},
            "parameters": _parameters(**overrides),
            "condition": {"type": "always"},
            "outputs": {"upper": "noiseUpper", "lower": "noiseLower",
                        "averageMove": "noiseAverageMove", "sessionOpen": "noiseSessionOpen",
                        "previousClose": "noisePreviousClose"},
        }],
    }


def _weekdays(start: date, count: int):
    values = []
    while len(values) < count:
        if start.weekday() < 5:
            values.append(start)
        start += timedelta(days=1)
    return values


def _rows(days, *, timezone="America/New_York", include_outside=False):
    rows = []
    for index, day in enumerate(days):
        times = [(9, 30), (10, 0), (16, 0)]
        if include_outside:
            times = [(9, 25), *times, (16, 5)]
        for hour, minute in times:
            stamp = datetime.combine(day, time(hour, minute), ZoneInfo(timezone)).astimezone(UTC)
            rows.append({"timestamp": stamp.isoformat(), "symbol": "MNQ", "timeframe": "5m",
                         "open": 100.0, "close": 101.0 + index / 10,
                         "high": 104.0, "low": 99.0, "volume": 1000})
    return rows


def _execute(rows, **parameters):
    config = _config(**parameters)
    return ComputationExecutor().execute(
        ComputationCompiler().compile(config), rows, variables={}, node_config=config,
    ).feature_rows


@pytest.mark.parametrize("sessions,minimum,bucket,timezone", [
    (14, 14, 5, "America/New_York"),
    (20, 10, 30, "America/Chicago"),
    (1, 1, 1, "UTC"),
])
def test_required_history_is_typed_prior_sessions(sessions, minimum, bucket, timezone):
    requirement = KERNEL.required_history(_parameters(
        sessions=sessions, minimumPeriods=minimum, bucketMinutes=bucket,
        sessionTimezone=timezone,
    ))
    assert requirement.bar_warmup == 0
    assert requirement.as_dict()["calendarWindows"] == [{
        "type": "session_time", "sessions": sessions, "minimumComparableSessions": minimum,
        "sessionTimezone": timezone, "bucketMinutes": bucket, "includeCurrent": False,
        "activeSessionOpen": "09:30", "activeSessionClose": "16:00",
    }]
    assert HistoryRequirement.coerce(requirement.as_dict()) == requirement


def test_thousands_of_bars_do_not_substitute_for_fourteen_prior_sessions():
    start = datetime(2025, 3, 25, tzinfo=UTC)
    rows = [{"timestamp": (start + timedelta(minutes=5 * i)).isoformat()} for i in range(1535)]
    requirement = KERNEL.required_history(_parameters())
    report = HistoryCoveragePlanner().evaluate(rows, requirement)
    assert not report.ready
    assert report.gaps[0].requirement_type == "session_time"
    assert report.gaps[0].required == 14
    assert report.gaps[0].available < 14


@pytest.mark.parametrize("start", [date(2025, 2, 24), date(2025, 10, 20)])
def test_fourteen_actual_same_local_buckets_cross_dst_and_weekends(start):
    days = _weekdays(start, 15)
    rows = _rows(days)
    requirement = KERNEL.required_history(_parameters())
    planner = HistoryCoveragePlanner()
    first_target = len(rows) - 3
    assert planner.evaluate(rows, requirement, evaluation_index=first_target).ready
    # A hole at the target local bucket is not healed by other times that day.
    assert not planner.evaluate(rows[1:], requirement, evaluation_index=first_target - 1).ready
    assert not planner.evaluate(rows[:first_target], requirement).ready
    offsets = {datetime.fromisoformat(row["timestamp"]).astimezone(ZoneInfo("America/New_York")).utcoffset()
               for row in rows}
    assert len(offsets) == 2


def test_current_session_and_future_rows_never_fill_history_coverage():
    days = _weekdays(date(2025, 2, 24), 16)
    rows = _rows(days)
    requirement = KERNEL.required_history(_parameters())
    first_fourteenth = 13 * 3
    report = HistoryCoveragePlanner().evaluate(rows, requirement, evaluation_index=first_fourteenth)
    assert not report.ready
    assert report.gaps[0].available == 13
    assert HistoryCoveragePlanner().evaluate(rows, requirement, evaluation_index=14 * 3).ready


@pytest.mark.parametrize("interval", [60, 300, 900])
def test_calendar_preload_is_not_scaled_to_source_timeframe(interval):
    end = datetime(2025, 4, 1, 13, 30, tzinfo=UTC)
    requirement = KERNEL.required_history(_parameters())
    assert HistoryCoveragePlanner.conservative_start(
        end, requirement, bar_interval_seconds=interval,
    ) == end - timedelta(days=42)


def test_kernel_keeps_formula_rth_and_current_exclusion_with_complete_history():
    rows = _rows(_weekdays(date(2025, 2, 24), 16), include_outside=True)
    values = _execute(rows)
    current = 14 * 5 + 2  # Fifteenth session, 10:00 local; fourteen prior observations.
    expected_move = sum((101.0 + i / 10) / 100.0 - 1 for i in range(14)) / 14
    previous_close = rows[13 * 5 + 3]["close"]
    assert values[current]["noiseAverageMove"] == pytest.approx(expected_move)
    assert values[current]["noiseUpper"] == pytest.approx(previous_close * (1 + expected_move))
    assert values[current]["noiseLower"] == pytest.approx(100 * (1 - expected_move))
    assert values[13 * 5 + 2]["noiseUpper"] is None
    assert values[14 * 5]["noiseUpper"] is None  # 09:25, outside RTH.
    assert values[14 * 5 + 4]["noiseUpper"] is None  # 16:05, outside RTH.
    assert _execute(rows[:current + 1])[-1]["noiseUpper"] == values[current]["noiseUpper"]
    changed = [dict(row) for row in rows]
    changed[current]["close"] = 10000.0
    changed_values = _execute(changed)
    assert changed_values[current]["noiseUpper"] == values[current]["noiseUpper"]
    assert changed_values[current]["noiseLower"] == values[current]["noiseLower"]


def test_compiler_and_mixed_timeframe_graph_keep_calendar_on_correct_source():
    workflow = StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "noise-calendar-mixed", "name": "Noise calendar history",
        "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "5m"},
        "nodes": [
            {"nodeId": "bars-5m", "type": "source.market_bars", "title": "Intraday",
             "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 1000}},
            {"nodeId": "bars-1d", "type": "source.market_bars", "title": "Daily",
             "config": {"symbol": "MNQ", "timeframe": "1d", "lookbackBars": 50}},
            {"nodeId": "noise", "type": "feature.indicator_pack", "title": "Noise", "config": _config()},
        ],
        "edges": [{"edgeId": "intraday-noise", "fromNodeId": "bars-5m", "toNodeId": "noise",
                   "fromOutputKey": "bars", "toInputKey": "bars"}],
    })
    engine = StrategyStudioWorkflowEngine()
    compiled = ComputationCompiler().compile(_config()).required_history
    assert compiled.has_calendar_windows
    assert engine._required_history_for_node(workflow, "bars-5m") == compiled
    assert engine._required_history_for_node(workflow, "bars-1d") == HistoryRequirement()
    assert engine._required_lookback_for_node(workflow, "bars-5m") == 0
