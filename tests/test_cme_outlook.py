import pytest
from ati_shared_sdk.common.market_data.cme_outlook import equity_index_outlook


def test_calendar_outlook_is_not_execution_evidence():
    rows = equity_index_outlook(2027)
    assert len(rows) == len({r['groupingDate'] for r in rows}) == 365
    assert not any(r['replayEligible'] for r in rows)
    assert len({r['holiday'] for r in rows if r['holiday']}) == 11
    assert rows[0]['scheduleState'] == 'CLOSED_PUBLISHED'
    assert rows[3]['planningOpenChicago'] == '2027-01-03T17:00:00-06:00'
    assert rows[-1]['scheduleState'] == 'OPEN_HOURS_PENDING'
    dates = {r['groupingDate']:r for r in rows}
    assert dates['2027-03-26']['reviewFrom'] == '2027-03-12'
    assert not dates['2027-03-26']['planningCloseChicago']
    assert dates['2027-03-15']['planningOpenChicago'] == '2027-03-14T17:00:00-05:00'
    assert dates['2027-11-08']['planningOpenChicago'] == '2027-11-07T17:00:00-06:00'
    with pytest.raises(ValueError):
        equity_index_outlook(2028)
