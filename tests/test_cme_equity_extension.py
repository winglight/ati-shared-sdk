from datetime import datetime, UTC, timedelta

import pytest

from ati_shared_sdk.common.market_data.cme_calendar import (
    CME_EQUITY_EVIDENCE_END, CME_EQUITY_EVIDENCE_HASH, V1_EVIDENCE_HASH,
    cme_equity_calendar_query_end, cme_equity_matching_sessions,
)
from ati_shared_sdk.common.market_data.context_calendar import expected_mnq_context_slots


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


@pytest.mark.parametrize('symbol', ['MNQ', 'MES', 'NQ', 'ES'])
def test_scheduled_sessions_through_2026(symbol):
    raw = cme_equity_matching_sessions('future.'+symbol, utc('2019-05-06'), utc('2027-01-01'))
    assert raw['evidenceHash'] == CME_EQUITY_EVIDENCE_HASH != V1_EVIDENCE_HASH
    sessions = {s['date']: s for s in raw['sessions']}
    assert len(sessions) == 1205 + 259 + 258 + 259
    for d in ('2024-03-29','2025-04-18','2026-01-01','2026-12-25'):
        assert d not in sessions
    for d, end in {
        '2024-07-03':'17:15','2024-07-04':'17:00','2024-11-29':'18:15','2024-12-24':'18:15',
        '2025-01-09':'14:30','2025-07-03':'17:15','2025-11-28':'18:15','2025-12-24':'18:15',
        '2026-04-03':'13:15','2026-06-19':'17:00','2026-07-02':'21:00','2026-07-03':'17:00',
        '2026-11-27':'18:15','2026-12-24':'18:15','2026-12-31':'22:00',
    }.items():
        assert sessions[d]['sessionClose'] == utc(d+'T'+end)
    assert sessions['2026-03-09']['sessionOpen'] == utc('2026-03-08T22:00')
    assert sessions['2026-11-02']['sessionOpen'] == utc('2026-11-01T23:00')
    assert sessions['2024-01-02']['sessionOpen'] == utc('2024-01-01T23:00')
    assert raw['evidenceBounds']['endTime'] == CME_EQUITY_EVIDENCE_END
    with pytest.raises(ValueError, match='evidence bounds'):
        cme_equity_matching_sessions('future.'+symbol, utc('2026-01-01'), utc('2027-01-02'))


def test_real_multi_timeframe_research_window_and_new_year_tail():
    start, end = utc('2019-05-06'), utc('2026-12-11T23:59:59')
    raw = cme_equity_matching_sessions('future.MNQ', start, end)
    assert raw['sessions'][-1]['date'] == '2026-12-11'
    daily = expected_mnq_context_slots('1d', start, end)
    assert [r['timestamp'].date().isoformat() for r in daily['slots']] == [r['date'] for r in raw['sessions']]
    hour = expected_mnq_context_slots('1h', start, end)
    labels = {r['timestamp'] for r in hour['slots']}
    assert utc('2024-07-03T17:00') in labels and utc('2024-07-03T18:00') not in labels
    assert utc('2024-03-29T12:00') not in labels
    quarter = expected_mnq_context_slots('15m', utc('2026-04-03'), utc('2026-04-04'))
    assert quarter['slots'][-1]['availableAt'] == utc('2026-04-03T13:15')
    assert cme_equity_calendar_query_end(start, utc('2027-01-01T05:00')) == CME_EQUITY_EVIDENCE_END
    later = utc('2027-01-03T23:00') + timedelta(microseconds=1)
    assert cme_equity_calendar_query_end(start, later) == later


def test_legacy_evidence_is_not_relabelled():
    raw = cme_equity_matching_sessions('future.MNQ', utc('2019-05-06'), utc('2024-01-01'))
    assert raw['evidenceHash'] == '3b294c9d18325f95adae29e8ce3a6e194734d8c7e6dc8c1aab319c9d9eab65be'
