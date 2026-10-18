from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.market_history_bounds import intraday_history_request_bounds, historical_bar_is_complete


@pytest.mark.parametrize('minutes', [1, 5])
def test_exclusive_query_and_inclusive_chunk_preserve_full_bar_boundaries(minutes):
    step = timedelta(minutes=minutes)
    start = datetime(2026,9,14,12,tzinfo=UTC)
    end = start + step*3 + timedelta(seconds=15)
    now = end + step*10
    begin, stop = intraday_history_request_bounds(start, end, step, now=now)
    assert begin == start-step
    assert stop == end
    assert historical_bar_is_complete(start+step*2, step, request_start=begin, request_end=stop)
    assert not historical_bar_is_complete(start+step*3, step, request_start=begin, request_end=stop)
    begin, stop = intraday_history_request_bounds(start, end, step, overall_end=now, now=now)
    assert stop == end+step
    assert historical_bar_is_complete(start+step*3, step, request_start=begin, request_end=stop)
    assert not historical_bar_is_complete(begin-timedelta(seconds=1), step, request_start=begin, request_end=stop)
    _, stop = intraday_history_request_bounds(start, end, step, overall_end=now, now=end)
    assert stop == end


@pytest.mark.parametrize('interval', [timedelta(0), timedelta(days=1)])
def test_calendar_and_invalid_intervals_require_their_own_rules(interval):
    now=datetime.now(UTC)
    with pytest.raises(ValueError):
        intraday_history_request_bounds(now, now, interval)
