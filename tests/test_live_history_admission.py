"""Live inactive-feature admission must not weaken active-session coverage."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.history_requirements import (
    HistoryCoveragePlanner, HistoryRequirement, SessionTimeHistoryWindow,
)

NY = ZoneInfo("America/New_York")


def row(day, clock):
    return {"timestamp": datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=NY)}


def bounded():
    return SessionTimeHistoryWindow(
        14, "America/New_York", 5, minimum_comparable_sessions=14,
        active_session_open="09:30", active_session_close="16:00",
    )


def history(count=30, clock="09:30"):
    days = []
    day = datetime(2026, 10, 15)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.date().isoformat())
        day -= timedelta(days=1)
    return [row(day, clock) for day in reversed(days)]


@pytest.mark.parametrize("clock", ["00:00", "07:35", "09:25", "16:05", "23:55"])
def test_inactive_window_is_not_an_impossible_bucket(clock):
    planner = HistoryCoveragePlanner()
    requirement = HistoryRequirement(14, (bounded(),))
    rows = history() + [row("2026-10-16", clock)]
    strict = planner.evaluate(rows, requirement)
    assert not strict.ready and strict.gaps[0].available == 0
    report = planner.evaluate_live(rows, requirement)
    assert report.ready and report.requirement == requirement
    assert report.evaluation_index == len(rows) - 1
    assert len(rows) == 31  # No destructive session filtering of source rows.


@pytest.mark.parametrize("clock", ["09:30", "16:00"])
def test_active_session_endpoints_remain_strict(clock):
    planner = HistoryCoveragePlanner()
    requirement = HistoryRequirement(14, (bounded(),))
    rows = history(clock=clock) + [row("2026-10-16", clock)]
    assert planner.evaluate_live(rows, requirement) == planner.evaluate(rows, requirement)
    assert planner.evaluate_live(rows, requirement).ready


def test_open_rechecks_fourteen_sessions_after_premarket_admission():
    planner = HistoryCoveragePlanner()
    requirement = HistoryRequirement(14, (bounded(),))
    rows = history(clock="07:35") + history(13)
    rows.sort(key=lambda r: r["timestamp"])
    rows.append(row("2026-10-16", "07:35"))
    assert planner.evaluate_live(rows, requirement).ready
    rows.append(row("2026-10-16", "09:30"))
    gap = planner.evaluate_live(rows, requirement).gaps[0]
    assert (gap.required, gap.available, gap.missing) == (14, 13, 1)
    assert gap.bucket_label == "09:30"


def test_inactive_windows_do_not_remove_plain_bar_warmup():
    report = HistoryCoveragePlanner().evaluate_live(
        [row("2026-10-16", "07:35")], HistoryRequirement(14, (bounded(),)),
    )
    assert not report.ready and report.gaps[0].requirement_type == "bars"


def test_active_windows_retain_upstream_prefix_obligation():
    report = HistoryCoveragePlanner().evaluate_live(
        history(14) + [row("2026-10-16", "09:30")],
        HistoryRequirement(14, (bounded(),)),
    )
    assert not report.ready
    assert report.gaps[0].requirement_type == "bars_before_calendar_window"


def test_mixed_unbounded_window_is_not_gated_by_equity_session():
    unbounded = SessionTimeHistoryWindow(14, "America/New_York", 5)
    requirement = HistoryRequirement(14, (bounded(), unbounded))
    rows = history() + [row("2026-10-16", "07:35")]
    report = HistoryCoveragePlanner().evaluate_live(rows, requirement)
    assert not report.ready and report.gaps[0].missing == 14
    assert len(report.requirement.calendar_windows) == 2


def test_distinct_timezones_each_choose_their_own_active_window():
    chicago = SessionTimeHistoryWindow(
        14, "America/Chicago", 5, active_session_open="06:00", active_session_close="15:00",
    )
    report = HistoryCoveragePlanner().evaluate_live(
        history() + [row("2026-10-16", "07:35")],
        HistoryRequirement(14, (bounded(), chicago)),
    )
    assert len(report.gaps) == 1
    assert report.gaps[0].session_timezone == "America/Chicago"
    assert report.gaps[0].bucket_label == "06:35"


@pytest.mark.parametrize("rows", [[], [row("2026-10-16", "07:35")]])
def test_bars_only_contract_is_unchanged(rows):
    requirement = HistoryRequirement.bars(14)
    planner = HistoryCoveragePlanner()
    assert planner.evaluate_live(rows, requirement) == planner.evaluate(rows, requirement)


def test_empty_calendar_history_still_fails():
    assert not HistoryCoveragePlanner().evaluate_live([], HistoryRequirement(0, (bounded(),))).ready


@pytest.mark.parametrize("clock", ["23:55", "00:00"])
def test_unbounded_overnight_contract_remains_strict_across_midnight(clock):
    requirement = HistoryRequirement(14, (SessionTimeHistoryWindow(14, "America/New_York", 5),))
    planner = HistoryCoveragePlanner()
    rows = history(clock=clock) + [row("2026-10-16", clock)]
    assert planner.evaluate_live(rows, requirement).ready
    assert planner.evaluate_live(rows, requirement) == planner.evaluate(rows, requirement)
    shallow = history(13, clock=clock) + [row("2026-10-16", clock)]
    assert planner.evaluate_live(shallow, requirement).gaps[0].missing == 1


def test_cross_midnight_bounded_contract_remains_rejected_not_silently_equity_gated():
    with pytest.raises(ValueError, match="ordered local times"):
        SessionTimeHistoryWindow(14, "America/Chicago", 5,
                                 active_session_open="18:00", active_session_close="17:00")


def test_admitted_inactive_noise_has_no_band_or_directional_entry():
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels.intraday_noise_area import (
        KERNEL, _compute,
    )
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import _compare_condition_value

    rows = history() + [row("2026-10-16", "07:35")]
    assert HistoryCoveragePlanner().evaluate_live(rows, HistoryRequirement(14, (bounded(),))).ready
    output = _compute(None, {
        "open": [100.0] * len(rows),
        "close": [101.0] * len(rows),
        "timestamp": [r["timestamp"] for r in rows],
    }, {item.name: item.default for item in KERNEL.definition.parameters})
    for key in ("upper", "lower", "averageMove", "sessionOpen"):
        assert output[key][-1] is None
    assert not _compare_condition_value(101.0, "gt", output["upper"][-1])
    assert not _compare_condition_value(101.0, "lt", output["lower"][-1])
