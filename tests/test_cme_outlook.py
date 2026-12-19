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


def _published_table(year):
    return f"""## {year} CME Globex Trading Schedule
U.S. HOLIDAY | INCLUDES THE FOLLOWING DATES: | HOLIDAY HOURS
New Year’s | 31 December {year-1} – 3 January {year} | link
Dr. Martin Luther King, Jr. | 17- 19 January {year} | link
Presidents Day | 14 - 16 February {year} | link
Good Friday | 26 -28 March {year} | link
Memorial Day | 30 May - 1 June {year} | link
Juneteenth | 17 - 18 June {year} | link
Independence Day | 4 - 6 July {year} | link
Labor Day | 5 - 7 September {year} | link
Thanksgiving | 24 - 26 November {year} | link
Christmas | 24 - 26 December {year} | link
New Year’s Eve | 31 December {year} Markets Open | link
"""


def test_parse_annual_projection(tmp_path):
    import csv
    from ati_shared_sdk.common.market_data.cme_annual import export_schedule, parse_schedule
    from ati_shared_sdk.common.market_data.cme_outlook import WINDOWS
    assert parse_schedule(2027, _published_table(2027)) == WINDOWS[2027]
    # Synthetic leap-year dates exercise only day counting, not actual sessions.
    source, dest = tmp_path / "in.txt", tmp_path / "out.csv"
    source.write_text(_published_table(2028))
    export_schedule(2028, source, dest)
    with dest.open(encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 366
    assert rows[59]['groupingDate'] == '2028-02-29'
    assert all(row['replayEligible'] == 'False' and not row['hoursSource'] for row in rows)


@pytest.mark.parametrize('old, new', [
    ('Globex Trading Schedule', 'Clearing Notices'), ('17- 19', '18- 19'),
    ('14 - 16 February', '14 - 16 January'), ('24 - 26 November', '30 - 31 November'),
    ('Thanksgiving', 'Unknown'), ('Juneteenth', 'Labor Day'),
    ('Juneteenth | 17 - 18 June 2027 | link', ''),
])
def test_reject_unreviewed_changes_without_replacing_csv(tmp_path, old, new):
    from ati_shared_sdk.common.market_data.cme_annual import export_schedule
    source, dest = tmp_path / "in.txt", tmp_path / "out.csv"
    source.write_text(_published_table(2027).replace(old, new))
    dest.write_text("prior")
    with pytest.raises(ValueError):
        export_schedule(2027, source, dest)
    assert dest.read_text() == "prior"
