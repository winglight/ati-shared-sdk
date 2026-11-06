from datetime import datetime,timedelta,UTC
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.market_data.preparation import resolve_native_bar_coverage
START=datetime(2025,3,10,13,30,tzinfo=UTC)
END=START+timedelta(minutes=200)
def manifest(exclusive=True,secondary=False):
    keys=['MNQ|1m']+(['MNQ|5m'] if secondary else [])
    return {'startTime':START.isoformat(),'endTime':END.isoformat(),'endExclusive':exclusive,'references':[],
      'datasetProfiles':{k:{'instrumentId':'future.MNQ','calendar':'CME_FUTURES','assetClass':'future'} for k in keys}}
def request(session='RTH'):
    return SimpleNamespace(execution=SimpleNamespace(marketSession=session),start_time=START,end_time=END)
class Reader:
    def __init__(self,count):self.count=count;self.calls=[]
    async def iter_timestamp_batches(self,locator,**kw):
        self.calls.append(kw)
        step=int(kw['timeframe'][:-1]);count=self.count if step==1 else 0
        yield [START+timedelta(minutes=i*step) for i in range(count)]
@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['backtest','simulation'])
@pytest.mark.parametrize('missing',[0,1,2])
async def test_native_actual_threshold(mode,missing):
    reader=Reader(200-missing)
    if missing<=1:
        result=await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=manifest())
        assert result[0]['missingBars']==missing
    else:
        with pytest.raises(ValueError):await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=manifest())
@pytest.mark.asyncio
async def test_no_session_unknown():
    with pytest.raises(ValueError,match='native_bar_coverage_unknown.*marketSession'):
        await resolve_native_bar_coverage(request(None),Reader(200),datasets=[('MNQ','1m')],manifest=manifest())
@pytest.mark.asyncio
@pytest.mark.parametrize('explicit',[None,'ETH'])
async def test_original_declared_session_and_conflict(explicit):
    req=request(explicit);req.execution.noOvernightSessionProfile={'session':'RTH'}
    if explicit is None:
        assert (await resolve_native_bar_coverage(req,Reader(199),datasets=[('MNQ','1m')],manifest=manifest()))[0]['missingRatio']==0.005
    else:
        with pytest.raises(ValueError,match='native_bar_coverage_unknown'):
            await resolve_native_bar_coverage(req,Reader(199),datasets=[('MNQ','1m')],manifest=manifest())
@pytest.mark.asyncio
@pytest.mark.parametrize('exclusive,passes',[(False,False),(True,True)])
async def test_final_label_uses_actual_prepared_endpoint(exclusive,passes):
    reader=Reader(199)
    if passes: assert (await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=manifest(exclusive)))[0]['missingRatio']==0.005
    else:
        with pytest.raises(ValueError):await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=manifest(exclusive))
    assert reader.calls[0]['end']==END+(timedelta(0) if exclusive else timedelta(microseconds=1))
@pytest.mark.asyncio
async def test_secondary_dataset_is_not_skipped():
    reader=Reader(200)
    with pytest.raises(ValueError):await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m'),('MNQ','5m')],manifest=manifest(secondary=True))
    assert [c['timeframe'] for c in reader.calls]==['1m','5m']
@pytest.mark.asyncio
async def test_dataset_endpoint_overrides_top_level():
    m=manifest(False);m['datasetEndExclusive']={'MNQ|1m':True}
    assert (await resolve_native_bar_coverage(request(),Reader(199),datasets=[('MNQ','1m')],manifest=m))[0]['missingRatio']==0.005
@pytest.mark.asyncio
async def test_unknown_profile_not_assumed():
    m=manifest();m['datasetProfiles']['MNQ|1m']['calendar']='UNKNOWN'
    with pytest.raises(ValueError,match='native_bar_coverage_unknown'):
        await resolve_native_bar_coverage(request(),Reader(200),datasets=[('MNQ','1m')],manifest=m)
@pytest.mark.asyncio
@pytest.mark.parametrize('session', [None, 'ETH'])
async def test_unavailable_cme_calendar_uses_prepared_timestamps(session):
    dataset = [('MNQ', '1m')]
    with pytest.raises(ValueError, match='exact CME equity calendar evidence bounds'):
        await resolve_native_bar_coverage(request('ETH'), Reader(200), datasets=dataset, manifest=manifest())
    rows = await resolve_native_bar_coverage(request(session), Reader(200), datasets=dataset,
                                             manifest=manifest(), allow_observed=True)
    assert rows == [{'datasetKey': 'MNQ|1m', 'coverageBasis': 'OBSERVED_TIMESTAMPS', 'observedBars': 200,
                     'firstBarTime': START.isoformat(), 'lastBarTime': (END-timedelta(minutes=1)).isoformat()}]
    with pytest.raises(ValueError, match=r'market_data_missing: MNQ\|1m'):
        await resolve_native_bar_coverage(request(session), Reader(0), datasets=dataset,
                                          manifest=manifest(), allow_observed=True)


@pytest.mark.asyncio
async def test_observed_fallback_does_not_override_known_missing_bars():
    with pytest.raises(ValueError, match='requested-window missing bars'):
        await resolve_native_bar_coverage(request('RTH'), Reader(198), datasets=[('MNQ', '1m')],
                                          manifest=manifest(), allow_observed=True)

@pytest.mark.asyncio
async def test_clipped_prepared_tail_keeps_full_expected_denominator():
    m=manifest();m['datasetEndTimes']={'MNQ|1m':(END-timedelta(minutes=2)).isoformat()}
    reader=Reader(198)
    with pytest.raises(ValueError):
        await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=m)
    assert reader.calls[0]['end']==END-timedelta(minutes=2)
