from copy import deepcopy
from datetime import UTC,datetime,timedelta
import pytest
from ati_shared_sdk.common.source_score_calendar import SourceScoreCalendar,calendar_hash
from ati_shared_sdk.common.source_scoring import SourceScoringContract
from ati_shared_sdk.common.source_execution_contract import SourceExecutionHistoryBinding
from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
from ati_shared_sdk.common.market_data.session_grid import session_bar_starts

START=datetime(2019,5,6,22,tzinfo=UTC)
END=datetime(2019,5,10,21,tzinfo=UTC)
STEP=timedelta(minutes=5)


def fixture(score_start=START,score_end=END):
    acc=SessionCoverageAccumulator(symbol='MNQ',timeframe='5m',instrument_id='future.MNQ',calendar_code='CME_FUTURES',session='ETH',timezone_name='America/New_York',start=START,end=END,source_version='v',source_manifest='a'*64)
    rows=acc.calendar_sessions()
    labels=[x for row in rows for x in session_bar_starts(row,STEP,start=START,end=END)]
    acc.add_timestamps(labels)
    proof=acc.finalize()
    history=SourceExecutionHistoryBinding(historyOrigin=START,historySourceVersionId='v',sourceManifestHash='a'*64,contractHash='b'*64)
    score=SourceScoringContract(historyBindingHash=history.binding_hash,frozenAuthorizationHash='c'*64,authorizedReadStart=START,authorizedReadEndExclusive=END,historyOrigin=START,scoreStart=score_start,scoreEndExclusive=score_end)
    packet={'schemaVersion':'source-score-calendar.v1','datasetKey':'MNQ|5m','session':'ETH','timezone':'America/New_York','window':{'startTime':START.isoformat(),'endTime':END.isoformat()},'sourceIdentity':{'sourceDatasetVersions':{'MNQ|5m':'v'},'sourceManifestHashes':{'MNQ|5m':'a'*64}},'sessions':rows,'coverage':[proof]}
    return score,history,packet,labels


def owner(score_start=START,score_end=END):
    score,h,p,labels=fixture(score_start,score_end)
    return SourceScoreCalendar(score,p,expected_calendar_hash=calendar_hash(p),history_binding=h),labels


def test_actual_audited_pause_and_complete_close_returns():
    c,labels=owner()
    for i,opened in enumerate(labels):c.observe(opened=opened,closed=opened+STEP,equity=10000+i)
    report=c.report()
    assert report['status']=='COMPLETE'
    assert len(report['sessionObservations'])==4
    assert len(report['sessionReturnObservations'])==3
    assert report['partialObservations']==[{'sessionId':'2019-05-07','reason':'NO_COMPLETE_IN_WINDOW_PREVIOUS_CLOSE'}]
    assert all(row['complete'] for row in report['sessionReturnObservations'])
    assert all(len(g.segments)==2 for g in c.grids) # historical 15min pause
    first=report['sessionReturnObservations'][0]
    assert first['pnl']==273 and first['return']==pytest.approx(first['equity']/first['startEquity']-1)


def test_nonpositive_session_retains_reconciled_observations_and_disables_all_daily_returns():
    calendar, labels = owner()
    breach = datetime(2019, 5, 8, 21, tzinfo=UTC)
    for opened in labels:
        closed = opened + STEP
        calendar.observe(opened=opened, closed=closed, equity=-50.0 if closed == breach else 10000.0)
    report = calendar.report()
    assert report['sessionReturnObservations'] == []
    assert report['nonpositiveEquity'] == {
        'sessionId': '2019-05-08', 'date': '2019-05-08', 'closeTime': breach.isoformat(),
        'equity': -50.0, 'previousCloseTime': '2019-05-07T21:00:00+00:00', 'startEquity': 10000.0,
    }
    assert len(report['sessionObservations']) == 4
    assert report['lastEquity'] == 10000.0


def test_boundary_partial_day_not_a_full_return_period():
    start=datetime(2019,5,7,15,tzinfo=UTC);end=datetime(2019,5,10,15,tzinfo=UTC)
    c,labels=owner(start,end)
    for i,opened in enumerate(x for x in labels if x<end):c.observe(opened=opened,closed=opened+STEP,equity=10000+i)
    result=c.report()
    assert len(result['sessionReturnObservations'])==2
    assert result['sessionReturnObservations'][0]['previousCloseTime']==datetime(2019,5,7,21,tzinfo=UTC).isoformat()
    assert result['partialObservations'][-1]['reason']=='PARTIAL_END'


def test_missing_interior_session_never_bridges_returns():
    c,labels=owner()
    for opened in labels:
        if datetime(2019,5,7,22,tzinfo=UTC)<=opened<datetime(2019,5,8,21,tzinfo=UTC):continue
        c.observe(opened=opened,closed=opened+STEP,equity=10000)
    with pytest.raises(ValueError,match='prefix_or_score_history_missing'):c.report()


def test_closed_gap_proves_real_pause_but_not_missing_data():
    c,_=owner()
    pause=datetime(2019,5,7,20,15,tzinfo=UTC)
    assert c.assert_closed_gap(pause,pause+timedelta(minutes=15))['noTradingExpected']
    with pytest.raises(ValueError,match='contains_trading'):c.assert_closed_gap(pause-STEP,pause)
    with pytest.raises(ValueError,match='outside_coverage'):c.assert_closed_gap(START-STEP,START)


@pytest.mark.parametrize('mutation',[lambda p:p.update(timezone='America/Chicago'),lambda p:p['sessions'].pop(1),lambda p:p['coverage'][0].update(calendarEvidenceHash='0'*64),lambda p:p['sourceIdentity']['sourceDatasetVersions'].update({'MNQ|5m':'fake'})])
def test_forged_calendar_rejected_even_with_recomputed_packet_hash(mutation):
    s,h,p,_=fixture();mutation(p)
    with pytest.raises(ValueError):SourceScoreCalendar(s,p,expected_calendar_hash=calendar_hash(p),history_binding=h)


def test_snapshot_resume_equivalent_and_no_per_bar_memory():
    c,labels=owner()
    for opened in labels[:300]:c.observe(opened=opened,closed=opened+STEP,equity=10000)
    restored=SourceScoreCalendar.restore(c.snapshot(),c.contract,c.packet,expected_calendar_hash=c.hash,history_binding=c.history)
    for obj in (c,restored):
        for opened in labels[300:]:obj.observe(opened=opened,closed=opened+STEP,equity=10001)
    assert c.report()==restored.report()
    assert len(c.seen)==4 and len(c.closes)==4
    bad=c.snapshot();bad['seen'][0]=-1
    with pytest.raises(ValueError,match='checkpoint_counts'):
        SourceScoreCalendar.restore(bad,c.contract,c.packet,expected_calendar_hash=c.hash,history_binding=c.history)


def test_final_missing_bar_not_inferred_as_closed_market():
    c,labels=owner()
    for opened in labels[:-1]:c.observe(opened=opened,closed=opened+STEP,equity=10000)
    with pytest.raises(ValueError,match='prefix_or_score_history_missing'):c.report()


def test_gate_validator_recomputes_native_observation_evidence():
    from ati_shared_sdk.common.source_score_calendar import validate_session_evidence
    c,labels=owner()
    for opened in labels:c.observe(opened=opened,closed=opened+STEP,equity=10000)
    evidence=c.report()
    kwargs=dict(expected_calendar_hash=c.hash,history_binding=c.history)
    assert validate_session_evidence(evidence,c.contract,c.packet,**kwargs)==evidence
    evidence['sessionReturnObservations'][0]['return']=100.
    with pytest.raises(ValueError,match='evidence_changed'):validate_session_evidence(evidence,c.contract,c.packet,**kwargs)


def test_future_checkpoint_observation_rejected():
    c,labels=owner()
    for opened in labels:c.observe(opened=opened,closed=opened+STEP,equity=10000)
    p=c.snapshot();p['lastOpen']=labels[0].isoformat();p['lastClose']=(labels[0]+STEP).isoformat();p['cursor']=0;p['indices'][0]=0;p['seen'][0]=1;p['closes'][0]=None
    with pytest.raises(ValueError,match='future_observation'):
        SourceScoreCalendar.restore(p,c.contract,c.packet,expected_calendar_hash=c.hash,history_binding=c.history)


@pytest.mark.parametrize('whole_session',[False,True])
def test_missing_prefix_is_not_hidden_by_complete_scoring_days(whole_session):
    score_start=datetime(2019,5,8,22,tzinfo=UTC)
    c,labels=owner(score_start)
    for opened in labels:
        if opened==labels[3] or (whole_session and opened<datetime(2019,5,7,21,tzinfo=UTC)):continue
        c.observe(opened=opened,closed=opened+STEP,equity=10000)
    with pytest.raises(ValueError,match='prefix_or_score_history_missing'):c.report()


def test_weekend_boundary_is_proved_without_monday_open_repricing(monkeypatch):
    import sys
    monkeypatch.setattr(sys.modules[__name__],'END',datetime(2019,5,13,21,tzinfo=UTC))
    score_start=datetime(2019,5,11,0,tzinfo=UTC);score_end=datetime(2019,5,12,12,tzinfo=UTC)
    c,labels=owner(score_start,score_end)
    for opened in labels:
        if opened>=score_end:break
        c.observe(opened=opened,closed=opened+STEP,equity=9999)
    last=datetime(2019,5,10,21,tzinfo=UTC)
    assert c.last_close==last
    assert c.assert_closed_gap(last,score_start)['noTradingExpected']
    assert c.assert_closed_gap(last,score_end)['noTradingExpected']
    r=c.report()
    assert r['lastObservedAt']==last.isoformat() and r['lastEquity']==9999
    assert r['sessionReturnObservations']==[] # no invented daily return
    with pytest.raises(ValueError,match='outside_coverage'):
        c.assert_closed_gap(last,datetime(2019,5,12,22,5,tzinfo=UTC))
