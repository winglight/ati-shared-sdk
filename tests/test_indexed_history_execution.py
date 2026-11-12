"""Indexed candidate location must preserve the scalar coverage authority."""
from datetime import UTC, datetime, timedelta
import random
from unittest.mock import patch

import pytest

from ati_shared_sdk.common.history_requirements import (
    HistoryCoveragePlanner, HistoryRequirement, SessionTimeHistoryWindow,
)
from ati_shared_sdk.common.market_data.history_execution import (
    _CausalHistoryIndex, first_ready_history_index,
)


def window(zone='America/New_York', **kwargs):
    return SessionTimeHistoryWindow(sessions=3, session_timezone=zone,
                                   bucket_minutes=60, **kwargs)


def source(origin, days=18):
    rng = random.Random(720)
    return [{'timestamp': origin + timedelta(days=day, minutes=minute)}
            for day in range(days) if day % 7 != 3
            for minute in range(0, 1440, 35) if rng.random() > .15]


@pytest.mark.parametrize('origin', [datetime(2024, 3, 1, tzinfo=UTC),
                                   datetime(2024, 10, 25, tzinfo=UTC)])
@pytest.mark.parametrize('windows', [(), (window(),),
    (window(include_current=True, minimum_comparable_sessions=2,
            active_session_open='09:30', active_session_close='16:00'),),
    (window(), window('Asia/Shanghai', include_current=True)),
    (window(active_session_open='09:30', active_session_close='16:00'),)])
@pytest.mark.parametrize('warmup', [0, 17, 120])
def test_index_and_first_ready_match_causal_scalar_prefixes(origin, windows, warmup):
    rows = source(origin)
    stamps = [row['timestamp'] for row in rows]
    requirement = HistoryRequirement(warmup, windows)
    index = _CausalHistoryIndex(stamps, requirement)
    planner = HistoryCoveragePlanner()
    scalar = [planner.evaluate(rows[:i + 1], requirement).ready for i in range(len(rows))]
    assert index.monotone_dates
    assert [index.ready(i) for i in range(len(rows))] == scalar
    for start_index in (0, 1, 49, len(rows) // 2, len(rows) - 1):
        expected = next((i for i in range(start_index, len(rows)) if scalar[i]), None)
        assert first_ready_history_index(rows, requirement, stamps[start_index]) == expected
    assert first_ready_history_index(rows, requirement, stamps[-1] + timedelta(seconds=1)) is None


def test_current_session_future_active_bucket_cannot_establish_readiness():
    rows = [{'timestamp': datetime(2024, 1, day, hour, tzinfo=UTC)}
            for day in (1, 2, 3) for hour in (8, 10)]
    requirement = HistoryRequirement(0, (SessionTimeHistoryWindow(
        sessions=3, session_timezone='UTC', bucket_minutes=1440,
        include_current=True, active_session_open='09:00', active_session_close='16:00'),))
    index = _CausalHistoryIndex([row['timestamp'] for row in rows], requirement)
    assert not index.ready(4)
    assert index.ready(5)
    assert first_ready_history_index(rows, requirement, rows[4]['timestamp']) == 5


def test_bucket_search_uses_only_bounded_number_of_scalar_admissions():
    rows = source(datetime(2024, 3, 1, tzinfo=UTC))
    requirement = HistoryRequirement(10, (window(),))
    original = HistoryCoveragePlanner.evaluate
    calls = []
    def measured(self, *args, **kwargs):
        calls.append(len(args[0]))
        return original(self, *args, **kwargs)
    with patch.object(HistoryCoveragePlanner, 'evaluate', measured):
        assert first_ready_history_index(rows, requirement, rows[0]['timestamp']) is not None
    assert len(calls) == 2


def test_retrograde_local_date_retains_scalar_fallback():
    rows = source(datetime(1969, 9, 25, tzinfo=UTC), days=12)
    requirement = HistoryRequirement(2, (window('Pacific/Kwajalein'),))
    scalar = next((i for i in range(len(rows))
                   if HistoryCoveragePlanner().evaluate(rows[:i + 1], requirement).ready), None)
    assert first_ready_history_index(rows, requirement, rows[0]['timestamp']) == scalar


def test_duplicate_and_unordered_clocks_still_fail():
    rows = source(datetime(2024, 1, 1, tzinfo=UTC))[:4]
    for bad in ([rows[0], rows[0]], list(reversed(rows))):
        with pytest.raises(ValueError, match='strictly increasing'):
            first_ready_history_index(bad, HistoryRequirement(1), rows[0]['timestamp'])
