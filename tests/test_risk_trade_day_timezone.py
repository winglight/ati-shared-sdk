from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.risk_runtime import evaluate_daily_trade_limit_rule, utc_trade_day_key


@pytest.mark.parametrize("value", [
    "2026-07-01T00:30:00Z", "2026-06-30T20:30:00-04:00", "2026-07-01T08:30:00+08:00",
    "2026-07-01T00:30:00", datetime(2026, 7, 1, 0, 30),
    datetime(2026, 7, 1, 0, 30, tzinfo=UTC),
])
def test_equivalent_trade_instants_cannot_bypass_daily_limit(value):
    assert utc_trade_day_key(value) == "2026-07-01"
    result = evaluate_daily_trade_limit_rule(
        rule_id="daily", rule_type="daily_trade_limit", scope="preEntry",
        signal={"timestamp": value}, params={"maxTradesPerDay": 1},
        trade_count_by_day={"2026-07-01": 1},
    )
    assert result["decision"] == "block"
    assert result["metrics"]["day"] == "2026-07-01"


@pytest.mark.parametrize("value", [None, "invalid", "2026-02-30T00:00:00Z"])
def test_active_daily_limit_fails_closed_without_valid_time(value):
    result = evaluate_daily_trade_limit_rule(
        rule_id="daily", rule_type="daily_trade_limit", scope="preEntry",
        signal={"timestamp": value}, params={"maxTradesPerDay": 1}, trade_count_by_day={},
    )
    assert result["decision"] == "block"
    assert "valid signal timestamp" in result["reason"]


def test_trade_day_contract_is_utc_separate_from_exchange_session():
    # CME Sunday evening belongs to Monday's Globex trade date, while the
    # existing daily-trade counter remains a UTC calendar-day counter.
    value = datetime(2026, 7, 5, 18, 30, tzinfo=ZoneInfo("America/New_York"))
    assert utc_trade_day_key(value) == "2026-07-05"
    assert utc_trade_day_key("2026-07-06T00:00:00Z") == "2026-07-06"
