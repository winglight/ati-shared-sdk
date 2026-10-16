from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo
import pytest
from ati_shared_sdk.common.history_requirements import HistoryRequirement, HistoryCoveragePlanner, SessionTimeHistoryWindow

NY=ZoneInfo('America/New_York')
def stamp(day, clock): return datetime.fromisoformat(day+'T'+clock).replace(tzinfo=NY).astimezone(UTC)
def row(day, clock): return {'timestamp':stamp(day,clock)}
def window(**kw): return SessionTimeHistoryWindow(14,'America/New_York',5,active_session_open='09:30',active_session_close='16:00',**kw)
def fixture():
    days=[]; d=datetime(2022,2,1)
    while d.date().isoformat()<'2022-03-21':
        if d.weekday()<5: days.append(d.date().isoformat())
        d+=timedelta(days=1)
    rows=[row(day,'09:30') for day in days]
    rows += [row('2022-02-28','08:25'),row('2022-03-21','08:25'),row('2022-03-21','09:30')]
    return sorted(rows,key=lambda x:x['timestamp'])

def test_rth_first_active_does_not_require_sparse_premarket_buckets():
    rows=fixture(); req=HistoryRequirement(14,(window(),)); planner=HistoryCoveragePlanner()
    assert planner.first_evaluation(rows,req,stamp('2022-03-18','19:10')).ready
    # The generic per-row checker is deliberately not globally relaxed.
    assert not planner.evaluate(rows[:-1],req).ready
    assert rows[-2]['timestamp']==stamp('2022-03-21','08:25')

def test_missing_actual_rth_history_still_fails():
    rows=[row('2022-03-18','09:30'),row('2022-03-21','08:25'),row('2022-03-21','09:30')]
    report=HistoryCoveragePlanner().first_evaluation(rows,HistoryRequirement(0,(window(),)),stamp('2022-03-21','08:00'))
    assert not report.ready and report.gaps[0].bucket_label=='09:30'
    assert report.gaps[0].available==1

def test_each_window_is_checked_separately_and_bounds_survive_roundtrip():
    bounded=window(); unbounded=SessionTimeHistoryWindow(14,'America/New_York',5)
    req=HistoryRequirement(0,(bounded,)).union(HistoryRequirement(0,(unbounded,)))
    assert len(req.calendar_windows)==2
    assert HistoryRequirement.coerce(req.as_dict()).as_dict()==req.as_dict()
    assert 'activeSessionOpen' not in unbounded.as_dict()
    assert not HistoryCoveragePlanner().first_evaluation(fixture(),req,stamp('2022-03-21','08:00')).ready

def test_premarket_only_batch_still_checks_bars():
    assert not HistoryCoveragePlanner().first_evaluation([row('2022-03-21','08:25')],HistoryRequirement(14,(window(),)),stamp('2022-03-21','08:00')).ready

@pytest.mark.parametrize('opened,closed', [('09:30',None),(None,'16:00'),('17:00','09:00'),('09:00+01:00','16:00')])
def test_invalid_active_bounds_rejected(opened,closed):
    with pytest.raises(ValueError): SessionTimeHistoryWindow(14,'America/New_York',5,active_session_open=opened,active_session_close=closed)

def test_coarse_bucket_does_not_count_outside_session_samples():
    rows=fixture(); rows=[{'timestamp':r['timestamp']-timedelta(minutes=30)} for r in rows[:-1]]+[row('2022-03-21','09:30')]
    req=HistoryRequirement(0,(SessionTimeHistoryWindow(14,'America/New_York',60,active_session_open='09:30',active_session_close='16:00'),))
    assert not HistoryCoveragePlanner().first_evaluation(rows,req,stamp('2022-03-21','09:30')).ready

def test_dst_and_closed_endpoint_use_exchange_local_time():
    w=window()
    assert w.active_at(datetime(2022,3,11,14,30,tzinfo=UTC))
    assert w.active_at(datetime(2022,3,14,13,30,tzinfo=UTC))
    assert w.active_at(stamp('2022-03-21','16:00'))
    assert not w.active_at(stamp('2022-03-21','16:01'))

def test_context_only_keeps_strict_last_row_obligation():
    req=HistoryRequirement(0,(window(),))
    rows=[row('2022-03-18','08:25')]
    assert not HistoryCoveragePlanner().first_evaluation(rows,req,stamp('2022-03-21','09:30')).ready

def test_premarket_cannot_hide_missing_upstream_prefix_at_active_row():
    rows=[row('2022-02-01','09:30')]
    for i in range(1,15): rows.append({'timestamp':rows[0]['timestamp']+timedelta(days=i)})
    req=HistoryRequirement(14,(window(),))
    result=HistoryCoveragePlanner().first_evaluation(rows,req,rows[-1]['timestamp'])
    assert result.gaps[0].requirement_type=='bars_before_calendar_window'
    assert result.gaps[0].available==0
