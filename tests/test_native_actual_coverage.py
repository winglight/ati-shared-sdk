"""Native research coverage reports actual rows; calendars are not admission."""
from datetime import datetime,timedelta,UTC
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.market_data.preparation import resolve_native_bar_coverage
START=datetime(2025,3,10,13,30,tzinfo=UTC)
END=START+timedelta(minutes=200)
def manifest(exclusive=True,secondary=False):
    return {'startTime':START.isoformat(),'endTime':END.isoformat(),'endExclusive':exclusive,'references':[]}
def request(session=None):
    return SimpleNamespace(execution=SimpleNamespace(marketSession=session),start_time=START,end_time=END)
class Reader:
    def __init__(self,count):self.count=count;self.calls=[]
    async def iter_timestamp_batches(self,locator,**kw):
        self.calls.append(kw)
        step=int(kw['timeframe'][:-1]);count=self.count if step==1 else 0
        yield [START+timedelta(minutes=i*step) for i in range(count)]
@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['backtest','simulation'])
@pytest.mark.parametrize('missing',[0,1,2,199,200])
async def test_no_theoretical_missing_bar_threshold(mode,missing):
    req=request();req.mode=mode
    row=(await resolve_native_bar_coverage(req,Reader(200-missing),datasets=[('MNQ','1m')],manifest=manifest()))[0]
    assert row['observedBars']==200-missing
    assert row['missingBars'] is row['missingRatio'] is row['expectedBars'] is row['coverageComplete'] is None
@pytest.mark.asyncio
@pytest.mark.parametrize('session',[None,'ETH','RTH'])
async def test_calendar_and_session_annotation_do_not_gate_actual_rows(session):
    req=request(session);req.execution.noOvernightSessionProfile={'session':'OTHER'}
    m=manifest();m['datasetProfiles']={'MNQ|1m':{'calendar':'UNKNOWN'}}
    row=(await resolve_native_bar_coverage(req,Reader(2),datasets=[('MNQ','1m')],manifest=m))[0]
    assert row['observedBars']==2
@pytest.mark.asyncio
@pytest.mark.parametrize('exclusive',[False,True])
async def test_final_label_uses_actual_prepared_endpoint(exclusive):
    reader=Reader(199)
    await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=manifest(exclusive))
    assert reader.calls[0]['end']==END+(timedelta(0) if exclusive else timedelta(microseconds=1))
@pytest.mark.asyncio
async def test_secondary_empty_dataset_is_reported_not_skipped_or_fabricated():
    reader=Reader(200)
    rows=await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m'),('MNQ','5m')],manifest=manifest(secondary=True))
    assert [r['observedBars'] for r in rows]==[200,0]
    assert rows[1]['firstBarTime'] is rows[1]['lastBarTime'] is None
@pytest.mark.asyncio
async def test_dataset_endpoint_overrides_top_level():
    m=manifest(False);m['datasetEndExclusive']={'MNQ|1m':True}
    reader=Reader(199)
    await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=m)
    assert reader.calls[0]['end']==END
@pytest.mark.asyncio
async def test_clipped_prepared_tail_is_not_a_fabricated_denominator():
    m=manifest();m['datasetEndTimes']={'MNQ|1m':(END-timedelta(minutes=2)).isoformat()}
    reader=Reader(198)
    rows=await resolve_native_bar_coverage(request(),reader,datasets=[('MNQ','1m')],manifest=m)
    assert rows[0]['observedBars']==198 and rows[0]['expectedBars'] is None
    assert reader.calls[0]['end']==END-timedelta(minutes=2)
