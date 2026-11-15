from copy import deepcopy
from datetime import datetime,UTC,timedelta
from types import SimpleNamespace as NS
import pytest
from ati_shared_sdk.common.market_data.input_sessions import (
 input_session_policy,bind_input_session_contract,snapshot_input_session_contract,
 input_session_source_bounds,bind_prepared_input_contract,filter_prepared_source_bars,request_input_session_contract)
from ati_shared_sdk.common.market_data.research_coverage import BAR_COVERAGE_POLICY
from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION as VERSION
from ati_shared_sdk.common.canonical_json import canonical_hash
T=datetime(2025,1,4,tzinfo=UTC);END=T+timedelta(days=2)

def snapshot(session='ETH'):
    bounds={'startTime':T.isoformat(),'endTime':END.isoformat()}
    return dict(startTime=bounds['startTime'],endTime=bounds['endTime'],datasets=[{'symbol':'CUSTOM','timeframe':'5m'}],
      references=[{'datasetKey':'CUSTOM|5m'}],barCoveragePolicy=dict(BAR_COVERAGE_POLICY),
      coverageDeferredToReplay=True,barCoverageDeferredReason='ACTUAL_INPUT_VALIDATION_AT_REPLAY',
      inputSessionPolicy=input_session_policy(session),sourceBarCoverage=[{
      'schemaVersion':'research-observed-coverage.v1','coverageBasis':'OBSERVED_TIMESTAMPS','observationStatus':'UNKNOWN',
      'datasetKey':'CUSTOM|5m','symbol':'CUSTOM','timeframe':'5m','window':bounds,'observedBars':None,
      'expectedBars':None,'missingBars':None,'missingRatio':None,'coverageComplete':None}])

def manifest():
    key='CUSTOM|5m';a=T+timedelta(hours=10);b=a+timedelta(minutes=20)
    return dict(startTime=T.isoformat(),endTime=END.isoformat(),endExclusive=True,datasets=[['CUSTOM','5m']],
      datasetStartTimes={key:T.isoformat()},datasetEndTimes={key:END.isoformat()},
      readSemanticsVersion=VERSION,references=[dict(datasetKey=key,checksum='a'*64,redisKey='cloud:studio-md:query:payload:'+'a'*64,
      rowCount=2,metadata=dict(chunkStartTime=a.isoformat(),chunkEndTime=b.isoformat(),readSemanticsVersion=VERSION))])

def bars():
    return [dict(timestamp=T+timedelta(hours=10,minutes=m),end=T+timedelta(hours=10,minutes=m+5),close=1) for m in (0,20)]

def test_unknown_eth_freezes_actual_scope_without_calendar_or_identity(monkeypatch):
    import ati_shared_sdk.common.market_data.session_profiles as cal
    monkeypatch.setattr(cal,'exact_session_profile',lambda *a:(_ for _ in ()).throw(AssertionError('calendar')))
    snap=snapshot();c=bind_input_session_contract(snap)
    assert c['schemaVersion']=='research-source-input-session.v2'
    assert snapshot_input_session_contract({**snap,'inputSessionContract':c})==c
    assert input_session_source_bounds(c)=={('CUSTOM','5m'):(T,END)}
    m=bind_prepared_input_contract(c,manifest())
    assert filter_prepared_source_bars(c,m,bars(),symbol='CUSTOM',timeframe='5m')==bars()
    m.update(sourceDatasetVersions={'CUSTOM|5m':'new'},sourceManifestHashes={'CUSTOM|5m':'catalog'})
    assert filter_prepared_source_bars(c,m,bars(),symbol='CUSTOM',timeframe='5m')==bars()

@pytest.mark.parametrize('fault',['hash','future','extra','missing','checksum','overlap','semantics','bool_count','end_type'])
def test_prepared_scope_and_bytes_binding_fail_closed(fault):
    c=bind_input_session_contract(snapshot());m=manifest()
    if fault=='hash':c['contentHash']='x'
    if fault=='future':m['references'][0]['metadata']['chunkEndTime']=(END+timedelta(minutes=1)).isoformat()
    if fault=='extra':m['datasets'].append(['OTHER','1m'])
    if fault=='missing':m['references']=[]
    if fault=='checksum':m['references'][0]['checksum']='bad'
    if fault=='overlap':m['references'].append(deepcopy(m['references'][0]))
    if fault=='semantics':m['references'][0]['metadata']['readSemanticsVersion']='old'
    if fault=='bool_count':m['references'][0]['rowCount']=True
    if fault=='end_type':m['endExclusive']='false'
    with pytest.raises(ValueError):bind_prepared_input_contract(c,m)

@pytest.mark.parametrize('fault',['future','duplicate','unfinished','completion','contract'])
def test_actual_bar_guards(fault):
    c=bind_input_session_contract(snapshot());m=bind_prepared_input_contract(c,manifest());b=bars()
    if fault=='future':b[0]['timestamp']=END
    if fault=='duplicate':b[1]=deepcopy(b[0])
    if fault=='unfinished':b[0]['is_closed']=False
    if fault=='completion':b[0]['end']=END+timedelta(minutes=1)
    if fault=='contract':m['inputSessionContractHash']='wrong'
    with pytest.raises(ValueError):filter_prepared_source_bars(c,m,b,symbol='CUSTOM',timeframe='5m')

def test_rth_requires_explicit_strategy_intervals_and_does_not_use_observed_day_alias():
    snap=snapshot('RTH')
    with pytest.raises(ValueError,match='explicit RTH'):bind_input_session_contract(snap)
    snap['inputSessionIntervals']={'CUSTOM|5m':[dict(startTime=(T+timedelta(hours=10,minutes=10)).isoformat(),endTime=(T+timedelta(hours=11)).isoformat())]}
    c=bind_input_session_contract(snap);m=bind_prepared_input_contract(c,manifest())
    assert filter_prepared_source_bars(c,m,bars(),symbol='CUSTOM',timeframe='5m')==bars()[1:]
    b=bars()[1:];b[0]['end']=T+timedelta(hours=12)
    with pytest.raises(ValueError,match='crosses explicit'):filter_prepared_source_bars(c,m,b,symbol='CUSTOM',timeframe='5m')
    c=deepcopy(c);c['datasets'][0]['intervals']=[];c['contentHash']=canonical_hash({k:v for k,v in c.items() if k!='contentHash'})
    m=bind_prepared_input_contract(c,manifest())
    assert filter_prepared_source_bars(c,m,bars(),symbol='CUSTOM',timeframe='5m')==[]

def test_generic_context_preserves_explicit_read_prefix_and_runtime_role():
    snap=snapshot();key='CUSTOM|1h';lower=T-timedelta(days=1)
    window={'startTime':lower.isoformat(),'endTime':END.isoformat()}
    snap['timeframe']='5m';snap['datasetRoles']={'CUSTOM|5m':'PRIMARY',key:'HIGHER_CONTEXT'}
    snap['contextSourceWindows']={key:window}
    snap['contextHistoryRequirements']={key:2};snap['contextEvaluationStartTime']=T.isoformat()
    snap['datasets'].append({'symbol':'CUSTOM','timeframe':'1h'})
    snap['references'][0]['coverageRole']='PRIMARY'
    snap['references'].append({'datasetKey':key,'coverageRole':'HIGHER_CONTEXT','requestedWindow':window})
    snap['sourceBarCoverage'][0]['coverageRole']='PRIMARY'
    row=deepcopy(snap['sourceBarCoverage'][0]);row.update(datasetKey=key,timeframe='1h',coverageRole='HIGHER_CONTEXT',window=window)
    snap['sourceBarCoverage'].append(row)
    c=bind_input_session_contract(snap)
    assert input_session_source_bounds(c)[('CUSTOM','1h')]==(lower,END)
    request=NS(execution=NS(researchInputSessionContract=c,researchDatasetRoles=snap['datasetRoles']))
    assert request_input_session_contract(request)==c
    request.execution.researchDatasetRoles={key:'PRIMARY','CUSTOM|5m':'PRIMARY'}
    with pytest.raises(ValueError):request_input_session_contract(request)
    # This scope must not masquerade as an actual available context prefix.
    from ati_shared_sdk.common.market_data.coverage_contract import validate_context_history
    with pytest.raises(ValueError):validate_context_history(snap['sourceBarCoverage'],requirements={key:2},evaluation_start=T)

@pytest.mark.parametrize('fault',['outside_query','interval_overlap','interval_scope','mode','changed_window'])
def test_scope_shape_and_rth_boundaries(fault):
    snap=snapshot('RTH');snap['inputSessionIntervals']={'CUSTOM|5m':[{'startTime':T.isoformat(),'endTime':END.isoformat()}]}
    c=bind_input_session_contract(snap);m=manifest()
    if fault=='outside_query':m['endTime']=(END+timedelta(days=1)).isoformat()
    if fault=='interval_overlap':c['datasets'][0]['intervals']*=2
    if fault=='interval_scope':c['datasets'][0]['intervals'][0]['endTime']=(END+timedelta(days=1)).isoformat()
    if fault=='mode':c['datasets'][0]['mode']='ACTUAL_WINDOW'
    if fault=='changed_window':c['datasets'][0]['window']['endTime']=T.isoformat()
    c['contentHash']=canonical_hash({k:v for k,v in c.items() if k!='contentHash'})
    with pytest.raises(ValueError):bind_prepared_input_contract(c,m)

def test_existing_v1_rth_contract_creation_read_and_filter_are_unchanged():
    from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
    start=datetime(2025,1,6,tzinfo=UTC);end=start+timedelta(days=1)
    acc=SessionCoverageAccumulator(symbol='SPY',timeframe='5m',instrument_id='equity.SPY',
        calendar_code='US_EQUITIES',session='RTH',timezone_name='America/New_York',
        start=start,end=end,source_version='old-version',source_manifest='a'*64)
    stamps=[t for session in acc.sessions for t in session.grid.iter_labels()]
    acc.add_timestamps(stamps);coverage=acc.finalize()
    snap=dict(startTime=start.isoformat(),endTime=end.isoformat(),datasets=[{'symbol':'SPY','timeframe':'5m'}],
        references=[{'datasetKey':'SPY|5m'}],sourceBarCoverage=[coverage],
        barCoveragePolicy=dict(BAR_COVERAGE_POLICY),inputSessionPolicy=input_session_policy('RTH'))
    c=bind_input_session_contract(snap)
    assert c['schemaVersion']=='research-source-input-session.v1'
    raw=NS(execution=NS(researchInputSessionContract=c,researchDatasetRoles=None))
    assert request_input_session_contract(raw)==c
    m=dict(datasetStartTimes={'SPY|5m':start.isoformat()},datasetEndTimes={'SPY|5m':end.isoformat()},
        sourceDatasetVersions={'SPY|5m':'old-version'},sourceManifestHashes={'SPY|5m':'a'*64})
    m=bind_prepared_input_contract(c,m)
    data=[{'timestamp':start+timedelta(hours=5),'end':start+timedelta(hours=5,minutes=5)},
          {'timestamp':stamps[0],'end':stamps[0]+timedelta(minutes=5)}]
    assert filter_prepared_source_bars(c,m,data,symbol='SPY',timeframe='5m')==data[1:]
    m['sourceDatasetVersions']['SPY|5m']='changed'
    with pytest.raises(ValueError):filter_prepared_source_bars(c,m,data,symbol='SPY',timeframe='5m')

def test_duplicate_manifest_declaration_is_not_an_exact_scope():
    c=bind_input_session_contract(snapshot());m=manifest();m['datasets']*=2
    with pytest.raises(ValueError,match='dataset scope'):bind_prepared_input_contract(c,m)

def test_unconsumed_rth_rows_do_not_gain_a_completion_gate():
    snap=snapshot('RTH');snap['inputSessionIntervals']={'CUSTOM|5m':[dict(startTime=(T+timedelta(hours=10,minutes=10)).isoformat(),endTime=(T+timedelta(hours=11)).isoformat())]}
    c=bind_input_session_contract(snap);m=bind_prepared_input_contract(c,manifest());b=bars()
    b[0]['is_closed']=False;b[0]['end']=END+timedelta(days=1)
    assert filter_prepared_source_bars(c,m,b,symbol='CUSTOM',timeframe='5m')==b[1:]
    b[1]['aggregationBoundary']=T+timedelta(hours=12)
    with pytest.raises(ValueError,match='crosses explicit'):filter_prepared_source_bars(c,m,b,symbol='CUSTOM',timeframe='5m')
