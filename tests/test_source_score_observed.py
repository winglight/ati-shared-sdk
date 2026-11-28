from copy import deepcopy
from datetime import datetime,UTC,timedelta
import pytest
from ati_shared_sdk.common.source_score_calendar import SourceScoreCalendar,calendar_hash,validate_session_evidence
from ati_shared_sdk.common.source_scoring import SourceScoringContract,SourceScoreLedger
from ati_shared_sdk.common.source_execution_contract import SourceExecutionHistoryBinding
T=datetime(2025,3,7,14,tzinfo=UTC);END=T+timedelta(days=5)

def owner(start=T,end=END,zone='America/Chicago'):
    history=SourceExecutionHistoryBinding(historyOrigin=T,historySourceVersionId='arbitrary-registered-source',sourceManifestHash='a'*64,contractHash='b'*64)
    packet={'schemaVersion':'source-score-calendar.v2','coverageBasis':'OBSERVED_TIMESTAMPS','observationStatus':'DEFERRED_TO_REPLAY',
      'datasetKey':'ANY|5m','timezone':zone,'window':{'startTime':T.isoformat(),'endTime':END.isoformat()}}
    contract=SourceScoringContract(historyBindingHash=history.binding_hash,frozenAuthorizationHash='c'*64,
      sourceCalendarHash=calendar_hash(packet),authorizedReadStart=T,authorizedReadEndExclusive=END,
      historyOrigin=T,scoreStart=start,scoreEndExclusive=end)
    return SourceScoreCalendar(contract,packet,expected_calendar_hash=calendar_hash(packet),history_binding=history)

def observe(c,points):
    for i,t in enumerate(points):c.observe(opened=t,closed=t+timedelta(minutes=5),equity=10000+i)

def test_sparse_weekend_dst_and_unknown_source_do_not_need_calendar(monkeypatch):
    import ati_shared_sdk.common.source_score_calendar as module
    monkeypatch.setattr(module,'exact_session_profile',lambda *a:(_ for _ in ()).throw(AssertionError('calendar gate')))
    c=owner();points=[T,T+timedelta(hours=1),T+timedelta(days=3)]
    observe(c,points);r=c.report()
    assert [d['date'] for d in r['sessionObservations']]==['2025-03-07','2025-03-10']
    assert [d['observedBarCount'] for d in r['sessionObservations']]==[2,1]
    assert r['status']=='OBSERVED' and r['coverageComplete'] is None
    assert r['missingSessions'] is r['completeCalendarIdentity'] is None
    assert r['sessionReturnObservations'][0]['pnl']==1
    assert all(d['complete'] is None and d['expectedBarCount'] is None for d in r['sessionObservations'])
    gap=c.assert_closed_gap(c.last_close,c.contract.scoreEndExclusive)
    assert gap['noObservedBars'] and gap['noTradingExpected'] is None

@pytest.mark.parametrize('fault',['owner','window','sessions','hash','history'])
def test_no_rebound_owner_or_future_scope(fault):
    c=owner();p=deepcopy(c.packet);contract=c.contract;h=c.history;digest=c.hash
    if fault=='owner':contract=contract.model_copy(update={'historyBindingHash':'d'*64})
    if fault=='window':p['window']['endTime']=(END+timedelta(days=1)).isoformat();digest=calendar_hash(p)
    if fault=='sessions':p['sessions']=[];digest=calendar_hash(p)
    if fault=='hash':digest='d'*64
    if fault=='history':h=h.model_copy(update={'historyOrigin':T-timedelta(days=1)})
    with pytest.raises(ValueError):SourceScoreCalendar(contract,p,expected_calendar_hash=digest,history_binding=h)

@pytest.mark.parametrize('fault',['duplicate','overlap','future','nan'])
def test_actual_clock_and_accounting_still_guarded(fault):
    c=owner();observe(c,[T]);kwargs=dict(opened=T+timedelta(minutes=10),closed=T+timedelta(minutes=15),equity=10000)
    if fault=='duplicate':kwargs.update(opened=T,closed=T+timedelta(minutes=5))
    if fault=='overlap':kwargs['opened']=T+timedelta(minutes=1)
    if fault=='future':kwargs.update(opened=END,closed=END+timedelta(minutes=5))
    if fault=='nan':kwargs['equity']=float('nan')
    with pytest.raises(ValueError):c.observe(**kwargs)

def test_checkpoint_resume_and_report_revalidation():
    c=owner();points=[T,T+timedelta(minutes=25),T+timedelta(days=2),T+timedelta(days=4)]
    observe(c,points[:2]);resume=SourceScoreCalendar.restore(c.snapshot(),c.contract,c.packet,expected_calendar_hash=c.hash,history_binding=c.history)
    for o in [c,resume]:observe(o,points[2:])
    assert c.report()==resume.report()
    assert len(c.days)==3
    r=c.report();kw=dict(expected_calendar_hash=c.hash,history_binding=c.history)
    assert validate_session_evidence(r,c.contract,c.packet,**kw)==r
    r['sessionReturnObservations'][0]['pnl']=99
    with pytest.raises(ValueError):validate_session_evidence(r,c.contract,c.packet,**kw)


def test_nonpositive_observed_close_is_retained_and_cannot_be_forged():
    c = owner()
    for opened, equity in ((T, 10000), (T + timedelta(days=3), -25), (T + timedelta(days=4), 500)):
        c.observe(opened=opened, closed=opened+timedelta(minutes=5), equity=equity)
    report = c.report()
    assert report['nonpositiveEquity']['date'] == '2025-03-10'
    assert report['nonpositiveEquity']['startEquity'] == 10000
    assert report['nonpositiveEquity']['equity'] == -25
    assert report['sessionReturnObservations'] == []
    assert [row['equity'] for row in report['sessionObservations']] == [10000, -25, 500]
    report['nonpositiveEquity']['startEquity'] = 500
    with pytest.raises(ValueError, match='source_calendar_evidence_changed'):
        validate_session_evidence(report, c.contract, c.packet, expected_calendar_hash=c.hash, history_binding=c.history)

@pytest.mark.parametrize('fault',['count','date','future','last','hash'])
def test_malformed_checkpoint_rejected(fault):
    c=owner();observe(c,[T]);p=c.snapshot()
    if fault=='count':p['days'][0]['observedBarCount']=0
    if fault=='date':p['days'][0]['date']='2025-03-10'
    if fault=='future':p['days'][0]['lastClose']=(END+timedelta(days=1)).isoformat()
    if fault=='last':p['lastEquity']=1
    if fault=='hash':p['calendarHash']='d'*64
    with pytest.raises(ValueError):SourceScoreCalendar.restore(p,c.contract,c.packet,expected_calendar_hash=c.hash,history_binding=c.history)

def test_source_score_ledger_does_not_change_actual_cash_equity_or_sessions():
    c=owner();ledger=SourceScoreLedger(c.contract,calendar=c.packet,history_binding=c.history)
    for t,e in [(T,10000),(T+timedelta(days=3),10100)]:
        ledger.before_bar(opened=t,closed=t+timedelta(minutes=5),cash=e,mark=100,position=None,point_value=1)
        ledger.after_bar(closed=t+timedelta(minutes=5),cash=e,equity=e,trades=[],mark=100)
    r=ledger.report()
    assert r['netPnl']==100 and r['scoredBars']==2
    assert r['ending']['markObservedAt']==(T+timedelta(days=3,minutes=5)).isoformat()
    assert r['sourceSessionEvidence']['coverageComplete'] is None
    assert len(r['sourceSessionEvidence']['sessionObservations'])==2
