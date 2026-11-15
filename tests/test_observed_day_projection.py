from datetime import datetime,UTC,timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,MagicMock
import pytest
from ati_shared_sdk.common.market_data.observed_days import ObservedDayProjection
T=datetime(2025,3,8,20,tzinfo=UTC);END=T+timedelta(days=3)

def row(t,**extra):return dict(timestamp=t,end=t+timedelta(minutes=5),availableAt=t+timedelta(minutes=5),**extra)

def test_actual_days_dst_gaps_no_theoretical_denominator():
    p=ObservedDayProjection(start=T,end=END,timezone_name='America/Chicago')
    p.add_timing_rows([row(T),row(T+timedelta(minutes=40)),row(T+timedelta(days=2))])
    days=p.finalize()
    assert [r['date'] for r in days]==['2025-03-08','2025-03-10']
    assert [r['observedBars'] for r in days]==[2,1]
    assert days[0]['endTime']==(T+timedelta(minutes=45)).isoformat().replace('+00:00','Z')
    assert all(r['coverageComplete'] is None and r['sessionBasis']=='OBSERVED_LOCAL_DAY' for r in days)

@pytest.mark.parametrize('fault',['null','revision','unfinished','future_end','missing_end'])
def test_unready_or_unknown_publication_not_claimed_plannable(fault):
    p=ObservedDayProjection(start=T,end=END)
    r=row(T)
    if fault=='null':r['availableAt']=None
    if fault=='revision':r['revisionAvailableAt']=END+timedelta(minutes=1)
    if fault=='unfinished':r['is_closed']=False
    if fault=='future_end':r['end']=END+timedelta(minutes=1)
    if fault=='missing_end':del r['end']
    p.add_timing_rows([r]);assert p.finalize()==[] and p.unknown==1

@pytest.mark.parametrize('fault',['duplicate','future','reverse'])
def test_clock_guard_not_identity_gate(fault):
    p=ObservedDayProjection(start=T,end=END);p.add_timing_rows([row(T)])
    t=T if fault=='duplicate' else END if fault=='future' else T-timedelta(minutes=1)
    with pytest.raises(ValueError):p.add_timing_rows([row(t)])

@pytest.mark.asyncio
async def test_real_arrow_multi_source_projection_keeps_each_day_set_and_authorized_window(monkeypatch):
    import json,hashlib,pyarrow as pa
    from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
    from ati_shared_sdk.common.market_data.read_semantics import BAR_TIMING_FIELDS,BAR_READ_SEMANTICS_VERSION
    import ati_shared_sdk.common.market_data.session_coverage as calendars
    monkeypatch.setattr(calendars,'SessionCoverageAccumulator',lambda **kw:(_ for _ in ()).throw(AssertionError('calendar gate')))
    payloads={};refs=[]
    for key,points in [('A|5m',[T,T+timedelta(days=2)]),('B|5m',[T+timedelta(days=1)])]:
        table=pa.Table.from_pylist([row(t) for t in points]);table=table.replace_schema_metadata({
            b'ati.read_semantics':BAR_READ_SEMANTICS_VERSION.encode(),b'ati.requested_fields':json.dumps(['timestamp',*BAR_TIMING_FIELDS]).encode()})
        sink=pa.BufferOutputStream()
        with pa.ipc.new_stream(sink,table.schema) as w:w.write_table(table)
        payload=sink.getvalue().to_pybytes();sha=hashlib.sha256(payload).hexdigest();rediskey='cloud:studio-md:query:payload:'+sha;payloads[rediskey]=payload
        refs.append(dict(datasetKey=key,redisKey=rediskey,checksum=sha,rowCount=len(points),metadata={
            'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION,'chunkStartTime':points[0].isoformat(),'chunkEndTime':points[-1].isoformat()}))
    manifest=dict(startTime=T.isoformat(),endTime=END.isoformat(),endExclusive=True,readSemanticsVersion=BAR_READ_SEMANTICS_VERSION,references=refs)
    pipe=NS(expire=MagicMock(),execute=AsyncMock());redis=NS(mget=AsyncMock(side_effect=lambda keys:[payloads[k] for k in keys]),pipeline=MagicMock(return_value=pipe))
    q=StudioMarketDataQueryClient(service_secret='test',redis_manager=NS(get_client=AsyncMock(return_value=redis)))
    q._open_reference_session=AsyncMock(return_value={});q._collect_reference_manifest=AsyncMock(return_value=manifest);q._close_reference_session=AsyncMock()
    result=await q.observed_market_coverage([('A','5m'),('B','5m')],start=T,end=END,include_day_projection=True,timezone_name='America/Chicago')
    assert [r['date'] for r in result['datasetDays']['A|5m']]==['2025-03-08','2025-03-10']
    assert [r['date'] for r in result['datasetDays']['B|5m']]==['2025-03-09']
    assert result['sessions']==[] and result['calendarProfiles']=={} and result['calendarOnly'] is False
    assert result['unknownDayObservationBars']=={'A|5m':0,'B|5m':0}
    assert result['coverageComplete'] is None
    args=q._open_reference_session.call_args.kwargs
    assert (args['start'],args['end'])==(T,END)
    q._close_reference_session.assert_awaited_once()
