"""Session metrics use actual frozen closes, never civil-day/ETH zero padding."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime.session_equity import (
    ResearchSessionEquity,
    eligible_session_manifest,
    session_manifest_hash,
)


def stamp(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def window(day, opened="13:30", closed="20:00"):
    start, end = f"{day}T{opened}:00Z", f"{day}T{closed}:00Z"
    return dict(date=day, startTime=start, endTime=end, sessionOpen=start, sessionClose=end)


def bars(row, *, minutes=5):
    moment, end = stamp(row["sessionOpen"]), stamp(row["sessionClose"])
    output = []
    while moment < end:
        output.append(
            dict(
                timestamp=moment,
                end=min(moment + timedelta(minutes=minutes), end),
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=100,
            )
        )
        moment += timedelta(minutes=minutes)
    return output


def tracker(rows, **kwargs):
    return ResearchSessionEquity(
        rows=rows,
        start=kwargs.pop("start", rows[0]["startTime"]),
        end=kwargs.pop("end", rows[-1]["endTime"]),
        timeframe=kwargs.pop("timeframe", "5m"),
        initial_cash=100000,
        **kwargs,
    )


def observe(subject, bar, *, equity=100000, before=False, after=False, trades=()):
    subject.observe_bar(
        bar, equity=equity, exposed_before=before, exposed_after=after, trades=trades
    )


def trade(row, pnl):
    return SimpleNamespace(
        entry_time=stamp(row["sessionOpen"]), exit_time=stamp(row["sessionClose"]), pnl=pnl
    )


def test_weekend_eth_holiday_context_does_not_create_sessions_and_flat_days_count():
    rows = [
        window("2024-11-01"),
        window("2024-11-04", "14:30", "21:00"),
        window("2024-11-29", "14:30", "18:00"),
    ]
    subject = tracker(rows)
    context = [
        dict(timestamp=stamp("2024-11-03T23:00:00Z")),
        dict(timestamp=stamp("2024-11-28T15:00:00Z")),
    ]
    all_bars = sorted(
        [*bars(rows[0]), *context, *bars(rows[1]), *bars(rows[2])], key=lambda row: row["timestamp"]
    )
    for bar in all_bars:
        observe(subject, bar)
    output, contract = subject.finalize(ending_equity=100000, trade_count=0)
    assert [row["date"] for row in output] == [row["date"] for row in rows]
    assert [row["observedBarCount"] for row in output] == [78, 78, 42]
    assert all(row["pnl"] == 0 and row["flat"] is True for row in output)
    assert [row["observationTime"] for row in output] == [row["sessionClose"] for row in rows]
    assert contract["outsideSessionObservationCount"] == 2
    assert contract["schemaVersion"] == "research-session-equity.v1"
    assert contract["sessionCount"] == 3


@pytest.mark.parametrize(
    "kind", ["missing_close", "only_close", "late_bar", "off_grid", "duplicate_bar"]
)
def test_incomplete_or_invalid_observed_intervals_cannot_certify_session(kind):
    row = window("2025-03-10")
    subject = tracker([row])
    replay = bars(row)
    if kind == "missing_close":
        replay.pop()
    elif kind == "only_close":
        replay = replay[-1:]
    elif kind == "late_bar":
        replay[-1]["timestamp"] += timedelta(minutes=1)
    elif kind == "off_grid":
        replay[20]["timestamp"] += timedelta(seconds=1)
    elif kind == "duplicate_bar":
        replay.insert(20, deepcopy(replay[19]))
    with pytest.raises(ValueError, match="missing actual|incomplete frozen|off-grid|duplicate"):
        for bar in replay:
            observe(subject, bar)
        subject.finalize(ending_equity=100000, trade_count=0)


@pytest.mark.parametrize("change", ["pnl", "exposure", "trade"])
@pytest.mark.parametrize(
    "moment", ["2025-03-09T23:00:00Z", "2025-03-10T12:00:00Z", "2025-03-10T20:00:00Z"]
)
def test_outside_window_pnl_exposure_or_trade_fails_without_discarding_economics(change, moment):
    row = window("2025-03-10")
    subject = tracker([row])
    outside_trade = SimpleNamespace(
        entry_time=stamp(moment), exit_time=stamp(moment) + timedelta(minutes=5), pnl=0
    )
    with pytest.raises(ValueError, match="outside"):
        observe(
            subject,
            dict(timestamp=stamp(moment)),
            equity=100001 if change == "pnl" else 100000,
            before=change == "exposure",
            trades=[outside_trade] if change == "trade" else [],
        )


def test_partial_boundary_session_is_ineligible_and_must_remain_flat():
    rows = [window("2025-03-07", "14:30", "21:00"), window("2025-03-10")]
    subject = tracker(rows, start="2025-03-07T15:00:00Z")
    assert [row["date"] for row in subject.manifest] == ["2025-03-10"]
    observe(subject, bars(rows[0])[10])
    with pytest.raises(ValueError, match="outside"):
        observe(subject, bars(rows[0])[11], equity=100001)


def test_exposure_cannot_cross_session_even_when_there_are_no_eth_bars():
    rows = [window("2025-03-07", "14:30", "21:00"), window("2025-03-10")]
    subject = tracker(rows)
    observe(subject, bars(rows[0])[-1], after=True)
    with pytest.raises(ValueError, match="exposure carried"):
        observe(subject, bars(rows[1])[0], before=True)


def test_terminal_exit_fees_replace_close_without_creating_an_extra_day():
    row = window("2025-03-10")
    subject = tracker([row])
    replay = bars(row)
    for bar in replay:
        observe(subject, bar, equity=100010, before=True, after=True)
    subject.settle_terminal(replay[-1], cash=100005.76, trades=[trade(row, 5.76)])
    output, contract = subject.finalize(ending_equity=100005.76, trade_count=1)
    assert len(output) == 1
    assert output[0]["pnl"] == pytest.approx(5.76)
    assert output[0]["flat"] is True
    assert contract["endingEquity"] == 100005.76


def test_terminal_liquidation_before_actual_close_cannot_create_close():
    row = window("2025-03-10")
    subject = tracker([row])
    bar = bars(row)[-2]
    observe(subject, bar, before=True, after=True)
    with pytest.raises(ValueError, match="no actual.*closing observation"):
        subject.settle_terminal(bar, cash=100000, trades=[trade(row, 0)])


@pytest.mark.parametrize(
    "mutation", ["duplicate", "date", "naive", "overlap", "bounds", "unordered"]
)
def test_invalid_frozen_calendar_fails_closed_including_outside_selected_window(mutation):
    rows = [window("2025-03-07", "14:30", "21:00"), window("2025-03-10")]
    if mutation == "duplicate":
        rows.append(deepcopy(rows[-1]))
    elif mutation == "date":
        rows[0]["date"] = "2025-03-77"
    elif mutation == "naive":
        rows[0]["sessionOpen"] = "2025-03-07T14:30:00"
    elif mutation == "overlap":
        rows[0]["sessionClose"] = rows[0]["endTime"] = "2025-03-10T15:00:00Z"
    elif mutation == "bounds":
        rows[0]["endTime"] = "2025-03-07T20:59:59Z"
    elif mutation == "unordered":
        rows.reverse()
    with pytest.raises(ValueError):
        eligible_session_manifest(rows, "2025-03-10T00:00:00Z", "2025-03-11T00:00:00Z")


def test_manifest_hash_normalizes_offsets_and_is_window_scoped():
    row = window("2025-03-10")
    offset = dict(
        date=row["date"],
        startTime="2025-03-10T09:30:00-04:00",
        sessionOpen="2025-03-10T09:30:00-04:00",
        endTime="2025-03-10T16:00:00-04:00",
        sessionClose="2025-03-10T16:00:00-04:00",
    )
    assert session_manifest_hash(
        eligible_session_manifest([row], row["startTime"], row["endTime"])
    ) == session_manifest_hash(
        eligible_session_manifest([offset], row["startTime"], row["endTime"])
    )


def test_early_close_partial_bar_requires_explicit_actual_end():
    row = window("2024-11-29", "14:30", "18:00")
    for explicit in [False, True]:
        subject = tracker([row], timeframe="1h")
        replay = bars(row, minutes=60)
        if not explicit:
            replay[-1].pop("end")
        for bar in replay:
            observe(subject, bar)
        if explicit:
            output, _ = subject.finalize(ending_equity=100000, trade_count=0)
            assert output[0]["observedBarCount"] == 4
        else:
            with pytest.raises(ValueError, match="missing actual"):
                subject.finalize(ending_equity=100000, trade_count=0)


def test_daily_bar_label_uses_frozen_actual_close():
    row = window("2025-03-10")
    row["startTime"] = "2025-03-10T04:00:00Z"
    subject = tracker([row], timeframe="1d")
    observe(subject, {"timestamp": stamp(row["startTime"])})
    output, _ = subject.finalize(ending_equity=100000, trade_count=0)
    assert output[0]["observationTime"] == row["sessionClose"]


def test_equal_and_opposite_unexplained_changes_do_not_pass_session_reconciliation():
    rows = [window("2025-03-07", "14:30", "21:00"), window("2025-03-10")]
    subject = tracker(rows)
    for index, row in enumerate(rows):
        for bar in bars(row):
            observe(subject, bar, equity=100010 if index == 0 else 100000, before=True)
    with pytest.raises(ValueError, match="its realized trade PnL"):
        subject.finalize(ending_equity=100000, trade_count=0)


@pytest.mark.parametrize("at_close", [False, True])
def test_same_bar_trade_labels_preserve_economics_but_cannot_enter_at_close(at_close):
    row = window("2025-03-10")
    subject = tracker([row])
    replay = bars(row)
    moment = stamp(row["sessionClose"] if at_close else row["sessionOpen"])
    execution = SimpleNamespace(entry_time=moment, exit_time=moment, pnl=10.0)
    if at_close:
        with pytest.raises(ValueError, match="outside an eligible"):
            observe(subject, replay[-1], equity=100010, trades=[execution])
    else:
        for index, bar in enumerate(replay):
            observe(subject, bar, equity=100010, trades=[execution] if index == 0 else [])
        output, _ = subject.finalize(ending_equity=100010, trade_count=1)
        assert output[0]["pnl"] == 10


@pytest.mark.parametrize(
    "field", ["initial_cash", "observation", "trade_pnl", "terminal_cash", "ending_equity"]
)
def test_boolean_is_not_numeric_evidence(field):
    row = window("2025-03-10")
    with pytest.raises(ValueError, match="invalid"):
        subject = ResearchSessionEquity(
            rows=[row],
            start=row["startTime"],
            end=row["endTime"],
            timeframe="5m",
            initial_cash=True if field == "initial_cash" else 100000,
        )
        for index, bar in enumerate(bars(row)):
            observe(
                subject,
                bar,
                equity=True if field == "observation" else 100000,
                trades=[trade(row, True)] if field == "trade_pnl" and index == 0 else [],
            )
        if field == "terminal_cash":
            subject.settle_terminal(bars(row)[-1], cash=True, trades=[])
        subject.finalize(ending_equity=True if field == "ending_equity" else 100000, trade_count=0)
