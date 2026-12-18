from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.historical_runtime.models import (
    HistoricalExecutionConfig as StudioBacktestExecutionConfig,
)
from ati_shared_sdk.common.historical_runtime.session_policy import entry_time, liquidation


def execution():
    return StudioBacktestExecutionConfig(
        hardLimits={"rthOnly": True, "overnightAllowed": False},
        researchSessionWindows=[
            {
                "startTime": "2024-07-03T04:00:00Z",
                "sessionOpen": "2024-07-03T13:30:00Z",
                "sessionClose": "2024-07-03T17:00:00Z",
            }
        ],
    )


def test_entry_uses_exact_early_close_and_daily_open():
    config = execution()
    assert entry_time(config, "2024-07-03T13:29:00Z", "1m") is None
    assert entry_time(config, "2024-07-03T16:59:00Z", "1m") is not None
    assert entry_time(config, "2024-07-03T16:59:00Z", "1m", at_close=True) is None
    assert entry_time(config, "2024-07-04T14:00:00Z", "1m") is None
    assert entry_time(config, "2024-07-03T04:00:00Z", "1d") == datetime(
        2024, 7, 3, 13, 30, tzinfo=timezone.utc
    )
    assert entry_time(config, "2024-07-03T04:00:00Z", "1d", at_close=True) is None


def test_liquidation_uses_close_only_when_observable_at_deadline():
    config = execution()
    entry = "2024-07-03T14:00:00Z"
    assert (
        liquidation(
            config, {"timestamp": "2024-07-03T16:55:00Z", "open": 100, "close": 101}, "1m", entry
        )
        is None
    )
    result = liquidation(
        config, {"timestamp": "2024-07-03T16:59:00Z", "open": 100, "close": 101}, "1m", entry
    )
    assert result["price"] == 101 and result["timestamp"].hour == 17
    crossed = liquidation(
        config, {"timestamp": "2024-07-03T16:30:00Z", "open": 100, "close": 999}, "1h", entry
    )
    assert crossed["price"] == 100 and crossed["timestamp"].minute == 30
    daily = liquidation(
        config, {"timestamp": "2024-07-03T04:00:00Z", "open": 100, "close": 101}, "1d", entry
    )
    assert daily["price"] == 101 and daily["timestamp"].hour == 17
    with pytest.raises(ValueError, match="no bar was available"):
        liquidation(config, {"timestamp": "2024-07-04T14:00:00Z"}, "1m", entry)


@pytest.mark.parametrize(("day", "close_hour"), [("2024-07-03", 17), ("2024-07-05", 20)])
def test_source_deadline_close_requires_the_bar_ending_at_the_cutoff(day, close_hour):
    config = StudioBacktestExecutionConfig(
        strategySessionClose={
            "schemaVersion": "strategy-session-close.v1",
            "noEntryBeforeCloseMinutes": 0,
            "forceCloseBeforeCloseMinutes": 0,
            "liquidationPricePolicy": "deadline_bar_close",
        },
        researchObservedBarPolicy={
            "schemaVersion": "research-observed-bar-days.v1",
            "timezone": "America/New_York",
            "flatTime": None,
        },
        noOvernightSessionWindows=[{
            "startTime": f"{day}T04:00:00Z",
            "sessionOpen": f"{day}T13:30:00Z",
            "sessionClose": f"{day}T{close_hour}:00:00Z",
        }],
    )
    cutoff = datetime.fromisoformat(f"{day}T{close_hour}:00:00+00:00")
    entry = f"{day}T14:00:00Z"
    final_bar = {"timestamp": f"{day}T{close_hour-1}:59:00Z", "open": 100, "close": 101}
    earlier_bar = {**final_bar, "timestamp": f"{day}T{close_hour-1}:58:00Z"}
    assert liquidation(config, earlier_bar, "1m", entry) is None
    result = liquidation(config, final_bar, "1m", entry)
    assert result["timestamp"] == cutoff
    assert result["priceSource"] == "close" and result["price"] == 101
    with pytest.raises(ValueError, match="no bar closed at the frozen session cutoff"):
        liquidation(config, final_bar, "5m", entry)
    with pytest.raises(ValueError, match="no bar was available"):
        liquidation(config, {**final_bar, "timestamp": cutoff.isoformat()}, "1m", entry)


def test_missing_calendar_is_not_a_permission_to_trade():
    with pytest.raises(ValueError, match="calendar is missing"):
        entry_time(
            StudioBacktestExecutionConfig(hardLimits={"rthOnly": True}),
            "2024-07-03T14:00:00Z",
            "1m",
        )
    assert entry_time(StudioBacktestExecutionConfig(), "2024-07-03T22:00:00Z", "1m") is not None


@pytest.mark.parametrize(
    ("day", "offset", "open_hour", "close_hour"),
    [
        ("2024-03-08", "-05:00", 14, 21),
        ("2024-03-11", "-04:00", 13, 20),
        ("2024-11-01", "-04:00", 13, 20),
        ("2024-11-04", "-05:00", 14, 21),
    ],
)
def test_frozen_sessions_use_instants_across_both_dst_transitions(
    day, offset, open_hour, close_hour
):
    config = StudioBacktestExecutionConfig(
        hardLimits={"rthOnly": True, "overnightAllowed": False},
        researchSessionWindows=[
            {
                "startTime": f"{day}T00:00:00{offset}",
                "sessionOpen": f"{day}T{open_hour}:30:00Z",
                "sessionClose": f"{day}T{close_hour}:00:00Z",
            }
        ],
    )
    opened = datetime.fromisoformat(f"{day}T{open_hour}:30:00+00:00")
    closed = datetime.fromisoformat(f"{day}T{close_hour}:00:00+00:00")
    assert entry_time(config, f"{day}T09:30:00{offset}", "1m") == opened
    assert entry_time(config, f"{day}T16:00:00{offset}", "1m") is None
    # The daily timestamp is a frozen label, not the opening instant.
    assert entry_time(config, f"{day}T00:00:00{offset}", "1d") == opened
    assert liquidation(
        config,
        {"timestamp": f"{day}T15:59:00{offset}", "open": 100, "close": 101},
        "1m",
        f"{day}T09:30:00{offset}",
    ) == {"timestamp": closed, "price": 101}


def test_frozen_session_policy_still_rejects_naive_wall_times():
    with pytest.raises(ValueError, match="timezone-aware"):
        entry_time(execution(), "2024-07-03T09:30:00", "1m")
