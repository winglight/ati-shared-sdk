from datetime import datetime, timedelta

from ati_shared_sdk.common.market_data.equity_calendar import EQUITY_ETH, EQUITY_NASDAQ_ETH
from ati_shared_sdk.common.market_data.observed_coverage import ObservedCoverageAccumulator, normalize
from ati_shared_sdk.common.market_data.research_coverage import slice_bar_coverage
from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
from ati_shared_sdk.common.market_data.session_grid import session_bar_starts
from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open


def stamp(value):
    return datetime.fromisoformat(value)


def test_equity_23x5_rollover_pause_and_asset_scope():
    opening = stamp("2026-12-07T02:00:00Z")
    pause = stamp("2026-12-07T08:55:00Z")
    equity = {"symbol": "ES", "sec_type": "STK", "extended_hours": True, "equity_eth": EQUITY_NASDAQ_ETH}
    assert not is_market_open(opening - timedelta(seconds=1), **equity)
    assert next_market_open(opening - timedelta(seconds=1), **equity) == opening
    assert is_market_open(opening, **equity)
    assert not is_market_open(pause, **equity)
    assert is_market_open(pause, sec_type="STK", extended_hours=True, equity_eth=EQUITY_ETH)
    assert next_market_open(pause, **equity) == stamp("2026-12-07T09:00:00Z")
    assert not is_market_open(opening, sec_type="STK", extended_hours=True)
    assert not is_market_open(opening, sec_type="STK")
    assert is_market_open(opening, symbol="MNQ", sec_type="FUT")


def test_exact_equity_rows_distinguish_legacy_session_and_venue_pause():
    start, end = stamp("2026-12-04T09:00:00Z"), stamp("2026-12-08T01:00:00Z")
    profile = exact_session_profile("US_EQUITIES_NASDAQ", "ETH", "etf.QQQ", "5m")
    rows = exact_session_schedule(profile, "etf.QQQ", start, end)["sessions"]
    assert [row["date"] for row in rows] == ["2026-12-04", "2026-12-07"]
    assert [row["sessionOpen"] for row in rows] == [start, stamp("2026-12-07T02:00:00Z")]
    accumulator = SessionCoverageAccumulator(symbol="QQQ", timeframe="5m", instrument_id="etf.QQQ",
        calendar_code="US_EQUITIES_NASDAQ", session="ETH", timezone_name="America/New_York",
        start=start, end=end, source_version="fixture", source_manifest="bar-labels")
    for row in rows:
        accumulator.add_timestamps(session_bar_starts(row, timedelta(minutes=5)))
    coverage = accumulator.finalize()
    assert [row["expectedBars"] for row in coverage["sessions"]] == [192, 275]
    assert coverage["missingBars"] == 0 and coverage["offGridBars"] == 0
    clipped = slice_bar_coverage(coverage, start=stamp("2026-12-07T08:55:00Z"), end=stamp("2026-12-07T09:05:00Z"))
    assert clipped["expectedBars"] == 1 and clipped["observedBars"] == 1


def test_equity_dst_and_holiday_early_close():
    profile = exact_session_profile("US_EQUITIES", "ETH", "equity.NVDA", "1m")
    rows = exact_session_schedule(profile, "equity.NVDA", stamp("2026-12-23T02:00:00Z"),
                                  stamp("2026-12-27T23:59:00Z"))["sessions"]
    assert [row["date"] for row in rows] == ["2026-12-23", "2026-12-24"]
    assert rows[-1]["sessionClose"] == stamp("2026-12-24T22:00:00Z")
    rows = exact_session_schedule(profile, "equity.NVDA", stamp("2027-03-12T02:00:00Z"),
                                  stamp("2027-03-16T00:00:00Z"))["sessions"]
    assert [row["sessionOpen"] for row in rows] == [stamp("2027-03-12T02:00:00Z"), stamp("2027-03-15T01:00:00Z")]


def test_observed_replay_labels_new_night_bars_without_claiming_coverage():
    start, end = stamp("2026-12-04T09:00:00Z"), stamp("2026-12-08T01:00:00Z")
    accumulator = ObservedCoverageAccumulator(symbol="QQQ", timeframe="5m", start=start, end=end,
                                              calendar="US_EQUITIES")
    night = stamp("2026-12-07T02:05:00Z")
    accumulator.add_timestamps([start, night, stamp("2026-12-07T09:00:00Z")])
    evidence = accumulator.finalize()
    summary = evidence["equityEthObservation"]
    assert [summary[name] for name in ("preLaunchBars", "postLaunchBars", "observedOvernightBars")] == [1, 2, 1]
    assert stamp(summary["firstObservedOvernightBar"]) == night
    assert evidence["coverageComplete"] is None and evidence["missingBars"] is None
    assert "equityEthObservation" not in normalize(evidence, start=night, end=end)
