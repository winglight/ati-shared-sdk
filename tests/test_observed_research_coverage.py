from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
import pytest
from ati_shared_sdk.common.market_data.observed_coverage import ObservedCoverageAccumulator, normalize, prefix_count
from ati_shared_sdk.common.market_data.preparation import resolve_native_bar_coverage, refresh_request_research_bar_coverage
from ati_shared_sdk.common.market_data.research_coverage import BAR_COVERAGE_POLICY, validate_source_bar_coverage
T=datetime(2025,3,10,13,30,tzinfo=UTC); END=T+timedelta(hours=2)

def observed(role=None, start=T, end=END, points=None):
    a=ObservedCoverageAccumulator(symbol='MNQ', timeframe='1h' if role=='HIGHER_CONTEXT' else '1m',start=start,end=end,role=role)
    if role in {'PRIMARY','HIGHER_CONTEXT'}:
        a.add_timing_rows([{'timestamp':p,'end':p+timedelta(minutes=1),'availableAt':p+timedelta(minutes=1)} for p in (points if points is not None else [start])])
    else:a.add_timestamps(points if points is not None else [start,end-timedelta(minutes=1)])
    return a.finalize()

def request(rows):
    return NS(start_time=T,end_time=END,timeframe='1m',market_data_snapshot_locator=None,market_data_source_bindings={},execution=NS(researchBarCoveragePolicy=BAR_COVERAGE_POLICY,researchSourceBarCoverage=rows))

@pytest.mark.asyncio
@pytest.mark.parametrize('count',[0,1,2,120])
async def test_native_uses_actual_rows_even_without_profile_session_or_calendar(monkeypatch,count):
    import ati_shared_sdk.common.market_data.session_coverage as c
    monkeypatch.setattr(c,'SessionCoverageAccumulator',lambda **kw:(_ for _ in ()).throw(AssertionError('calendar gate')))
    async def batches(*args,**kw):yield [T+timedelta(minutes=i) for i in range(count)]
    rows=await resolve_native_bar_coverage(request([]),NS(iter_timestamp_batches=batches),datasets=[('MNQ','1m')],manifest={'startTime':T.isoformat(),'endTime':END.isoformat(),'endExclusive':True,'references':[]})
    assert rows[0]['observedBars']==count
    assert rows[0]['coverageComplete'] is rows[0]['expectedBars'] is rows[0]['missingRatio'] is None

@pytest.mark.parametrize('points',[[T,T],[T+timedelta(minutes=1),T],[END]])
def test_actual_corrupt_clock_rejected(points):
    with pytest.raises(ValueError):observed(points=points)

@pytest.mark.asyncio
async def test_refresh_old_calendar_annotations_uses_actual_loader_not_old_calendar():
    old={'datasetKey':'MNQ|1m','symbol':'MNQ','timeframe':'1m','window':{'startTime':T.isoformat(),'endTime':END.isoformat()},'calendar':'NO_SUCH_CALENDAR','observedBars':999,'coverageComplete':True}
    req=request([old]); fresh=observed()
    query=NS(observed_market_coverage=AsyncMock(return_value={'coverage':[fresh]}),market_session_coverage=AsyncMock(side_effect=AssertionError('old calendar')))
    result=await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m')])
    assert result==[fresh];assert old['observedBars']==999
    query.market_session_coverage.assert_not_called()

@pytest.mark.asyncio
async def test_permission_errors_never_become_empty_coverage():
    req=request([observed()]);old=req.execution.researchSourceBarCoverage
    query=NS(observed_market_coverage=AsyncMock(side_effect=PermissionError('denied')))
    with pytest.raises(PermissionError):await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m')])
    assert req.execution.researchSourceBarCoverage is old

def test_legacy_and_clipped_counts_are_unknown_not_fabricated():
    row=observed(); old={**row};old.pop('coverageBasis');old.update(expectedBars=999,coverageComplete=True)
    assert normalize(old,start=T,end=END)['observedBars'] is None
    assert normalize(row,start=T+timedelta(minutes=30),end=END)['observedBars'] is None
    assert normalize(old,start=T,end=END)['coverageComplete'] is None

def test_context_uses_actual_availability_prefix_not_expected_calendar():
    a=ObservedCoverageAccumulator(symbol='X',timeframe='1h',start=T,end=END,role='HIGHER_CONTEXT')
    a.add_timing_rows([{'timestamp':T,'availableAt':T+timedelta(minutes=90)}, {'timestamp':T+timedelta(hours=1),'availableAt':T+timedelta(minutes=61)}])
    assert prefix_count(a.finalize(),as_of=T+timedelta(minutes=80))==0
    assert prefix_count(a.finalize(),as_of=T+timedelta(minutes=90))==2

@pytest.mark.asyncio
async def test_real_context_requirements_still_block_insufficient_actual_history():
    floor=T-timedelta(hours=2)
    primary=observed(role='PRIMARY');context=observed(role='HIGHER_CONTEXT',start=floor,end=END,points=[floor])
    req=request([primary,context]);e=req.execution
    e.researchDatasetRoles={'MNQ|1m':'PRIMARY','MNQ|1h':'HIGHER_CONTEXT'}
    e.researchContextHistoryRequirements={'MNQ|1h':2}
    e.researchContextEvaluationStartTime=(T+timedelta(minutes=1)).isoformat()
    e.researchContextSourceWindows={'MNQ|1h':{'startTime':floor.isoformat().replace('+00:00','Z'),'endTime':END.isoformat().replace('+00:00','Z')}}
    e.researchContextReadWindows=e.researchContextSourceWindows
    q=NS(observed_market_coverage=AsyncMock(return_value={'coverage':[primary,context]}))
    with pytest.raises(ValueError,match='insufficient'):await refresh_request_research_bar_coverage(req,q,datasets=[('MNQ','1m'),('MNQ','1h')])
    e.researchContextHistoryRequirements={'MNQ|1h':1}
    assert len(await refresh_request_research_bar_coverage(req,q,datasets=[('MNQ','1m'),('MNQ','1h')]))==2

@pytest.mark.asyncio
async def test_context_future_read_rejected_before_query():
    req=request([observed()]); e=req.execution
    e.researchDataWindow={'startTime':T.isoformat(),'endTime':END.isoformat()}
    e.researchContextSourceWindows={'MNQ|1h':{'startTime':T.isoformat(),'endTime':(END+timedelta(days=1)).isoformat()}}
    q=NS(observed_market_coverage=AsyncMock())
    with pytest.raises(ValueError,match='authorized'):await refresh_request_research_bar_coverage(req,q,datasets=[('MNQ','1m')])
    q.observed_market_coverage.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize('fault',[None,'checksum','rowcount','permission'])
async def test_observed_query_reads_real_arrow_without_calendar_and_closes(fault,monkeypatch):
    import hashlib, pyarrow as pa
    from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
    sink=pa.BufferOutputStream();table=pa.table({'timestamp':pa.array([T,T+timedelta(minutes=99)],type=pa.timestamp('us',tz='UTC'))})
    with pa.ipc.new_stream(sink,table.schema) as writer:writer.write_table(table)
    payload=sink.getvalue().to_pybytes();sha=hashlib.sha256(payload).hexdigest();key='cloud:studio-md:query:payload:'+sha
    raw={'startTime':T.isoformat(),'endTime':END.isoformat(),'endExclusive':True,'references':[{'datasetKey':'MNQ|1m','redisKey':key,'checksum':sha,'rowCount':3 if fault=='rowcount' else 2,'metadata':{'chunkStartTime':T.isoformat(),'chunkEndTime':(T+timedelta(minutes=99)).isoformat()}}]}
    pipe=NS(expire=MagicMock(),execute=AsyncMock())
    redis=NS(mget=AsyncMock(return_value=[payload+b'corrupt' if fault=='checksum' else payload]),pipeline=MagicMock(return_value=pipe))
    query=StudioMarketDataQueryClient(service_secret='test',redis_manager=NS(get_client=AsyncMock(return_value=redis)))
    query._open_reference_session=AsyncMock(return_value={'sessionId':'test'})
    query._collect_reference_manifest=AsyncMock(return_value=raw)
    if fault=='permission':query._collect_reference_manifest.side_effect=PermissionError('denied')
    query._close_reference_session=AsyncMock()
    import ati_shared_sdk.common.market_data.session_coverage as c
    monkeypatch.setattr(c,'SessionCoverageAccumulator',lambda **kw:(_ for _ in ()).throw(AssertionError('calendar')))
    if fault:
        with pytest.raises(Exception) as exc:await query.observed_market_coverage([('MNQ','1m')],start=T,end=END)
        assert ('checksum' if fault=='checksum' else 'row count' if fault=='rowcount' else 'denied') in str(exc.value)
    else:
        result=await query.observed_market_coverage([('MNQ','1m')],start=T,end=END)
        assert result['coverage'][0]['observedBars']==2
        from ati_shared_sdk.common.canonical_json import canonical_hash
        expected={'datasetKey':'MNQ|1m','window':result['coverage'][0]['window'],'references':[{'checksum':sha,'rowCount':2,'chunkStartTime':raw['references'][0]['metadata']['chunkStartTime'],'chunkEndTime':raw['references'][0]['metadata']['chunkEndTime']}]}
        assert result['coverage'][0]['observationManifestHash']==canonical_hash(expected)
        assert result['coverage'][0]['coverageComplete'] is None
    query._close_reference_session.assert_awaited_once()
    assert query._open_reference_session.call_args.kwargs['require_complete_coverage'] is False

@pytest.mark.asyncio
@pytest.mark.parametrize('fault',[None,'future_chunk','unfinished','future_availability','null_availability','late_revision'])
async def test_actual_context_query_preserves_physical_scope_and_causal_clock(fault):
    import hashlib,json,pyarrow as pa
    from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
    from ati_shared_sdk.common.market_data.read_semantics import BAR_TIMING_FIELDS,BAR_READ_SEMANTICS_VERSION
    start=T-timedelta(hours=2)
    available=None if fault=='null_availability' else T+timedelta(minutes=20) if fault=='future_availability' else T-timedelta(hours=1)
    table=pa.table({'timestamp':pa.array([start],type=pa.timestamp('us',tz='UTC')),
        'end':pa.array([start+timedelta(hours=1)],type=pa.timestamp('us',tz='UTC')),
        'availableAt':pa.array([available],type=pa.timestamp('us',tz='UTC')),
        'is_closed':pa.array([fault!='unfinished'])})
    if fault=='late_revision':table=table.append_column('revisionAvailableAt',pa.array([T+timedelta(minutes=20)],type=pa.timestamp('us',tz='UTC')))
    table=table.replace_schema_metadata({b'ati.read_semantics':BAR_READ_SEMANTICS_VERSION.encode(),b'ati.requested_fields':json.dumps(['timestamp',*BAR_TIMING_FIELDS]).encode()})
    sink=pa.BufferOutputStream()
    with pa.ipc.new_stream(sink,table.schema) as w:w.write_table(table)
    payload=sink.getvalue().to_pybytes();sha=hashlib.sha256(payload).hexdigest()
    raw={'startTime':start.isoformat(),'endTime':END.isoformat(),'endExclusive':True,'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION,
         'references':[{'datasetKey':'ANY|1h','redisKey':'cloud:studio-md:query:payload:'+sha,'checksum':sha,'rowCount':1,
            'metadata':{'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION,'chunkStartTime':start.isoformat(),'chunkEndTime':(END if fault=='future_chunk' else start).isoformat()}}]}
    raw['references'].append({**raw['references'][0], 'datasetKey':'ANY|1m'})
    pipe=NS(expire=MagicMock(),execute=AsyncMock());redis=NS(mget=AsyncMock(return_value=[payload]),pipeline=MagicMock(return_value=pipe))
    q=StudioMarketDataQueryClient(service_secret='test',redis_manager=NS(get_client=AsyncMock(return_value=redis)))
    q._open_reference_session=AsyncMock(return_value={});q._collect_reference_manifest=AsyncMock(return_value=raw);q._close_reference_session=AsyncMock()
    call=lambda:q.observed_market_coverage([('ANY','1m'),('ANY','1h')],start=start,end=END,
        dataset_roles={'ANY|1m':'PRIMARY','ANY|1h':'HIGHER_CONTEXT'},source_windows={'ANY|1h':{'startTime':start.isoformat(),'endTime':END.isoformat()}})
    if fault in {'future_chunk','unfinished'}:
        with pytest.raises(ValueError):await call()
        if fault=='future_chunk':redis.mget.assert_not_called()
    else:
        result=await call();row=next(r for r in result['coverage'] if r['datasetKey']=='ANY|1h')
        assert row['observedBars']==1
        assert prefix_count(row,as_of=T)==(0 if fault in {'future_availability','null_availability','late_revision'} else 1)
        assert 'calendar' not in row and 'instrumentId' not in row
    q._close_reference_session.assert_awaited_once()

@pytest.mark.asyncio
async def test_query_cancellation_closes_session_without_fallback():
    import asyncio
    from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
    q=StudioMarketDataQueryClient(service_secret='test')
    q._open_reference_session=AsyncMock(return_value={})
    q._collect_reference_manifest=AsyncMock(side_effect=asyncio.CancelledError())
    q._close_reference_session=AsyncMock()
    with pytest.raises(asyncio.CancelledError):await q.observed_market_coverage([('X','1m')],start=T,end=END)
    q._close_reference_session.assert_awaited_once()
