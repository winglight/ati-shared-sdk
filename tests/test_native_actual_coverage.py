from datetime import datetime,timedelta,UTC
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.market_data.preparation import resolve_native_bar_coverage
from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
from ati_shared_sdk.common.market_data.query_client import _source_session_timezone

START=datetime(2025,3,10,13,30,tzinfo=UTC)
END=START+timedelta(minutes=200)

def coverage(missing):
    a=SessionCoverageAccumulator(symbol='MNQ',timeframe='1m',instrument_id='future.MNQ',calendar_code='CME_FUTURES',session='RTH',timezone_name='America/New_York',start=START,end=END,source_version=None,source_manifest=None)
    a.add_timestamps([START+timedelta(minutes=i) for i in range(200-missing)])
    return a.finalize()

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['backtest','simulation'])
@pytest.mark.parametrize('missing',[0,1,2])
async def test_native_actual_threshold(mode,missing):
    request=SimpleNamespace(execution=SimpleNamespace(marketSession='RTH'),start_time=START,end_time=END)
    class Client:
        async def market_session_coverage(self,*args,**kw):
            assert kw['timezone_name'] is None
            assert kw['session']=='RTH'
            return {'coverage':[coverage(missing)]}
    if missing<=1:
        result=await resolve_native_bar_coverage(request,Client(),datasets=[('MNQ','1m')])
        assert result[0]['missingBars']==missing
    else:
        with pytest.raises(ValueError):await resolve_native_bar_coverage(request,Client(),datasets=[('MNQ','1m')])

@pytest.mark.asyncio
async def test_no_session_stays_unknown_without_query():
    request=SimpleNamespace(execution=SimpleNamespace(marketSession=None))
    with pytest.raises(ValueError,match='native_bar_coverage_unknown.*marketSession'):
        await resolve_native_bar_coverage(request,object(),datasets=[('MNQ','1m')])

def test_timezone_comes_from_authoritative_actual_profile():
    profile={'calendar':'CME_FUTURES','instrumentId':'future.MNQ','timeframe':'1m'}
    assert _source_session_timezone(profile,'ETH')=='America/New_York'
    with pytest.raises(ValueError):_source_session_timezone({**profile,'instrumentId':'future.UNKNOWN'},'ETH')

@pytest.mark.asyncio
@pytest.mark.parametrize('explicit',[None,'ETH'])
async def test_original_declared_session_is_used_but_conflict_is_unknown(explicit):
    request=SimpleNamespace(execution=SimpleNamespace(marketSession=explicit,noOvernightSessionProfile={'session':'RTH'}),start_time=START,end_time=END)
    class Client:
        async def market_session_coverage(self,*args,**kw):
            assert kw['session']=='RTH'
            return {'coverage':[coverage(1)]}
    if explicit is None:
        assert (await resolve_native_bar_coverage(request,Client(),datasets=[('MNQ','1m')]))[0]['missingRatio']==0.005
    else:
        with pytest.raises(ValueError,match='native_bar_coverage_unknown'):
            await resolve_native_bar_coverage(request,Client(),datasets=[('MNQ','1m')])

@pytest.mark.asyncio
async def test_public_pipeline_does_not_fall_back_to_catalog_ranges():
    from ati_shared_sdk.common.market_data.preparation import HistoricalMarketDataPipeline
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('native_unknown_fixtures',Path(__file__).with_name('test_legacy_identity_only_preparation.py'))
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    request=fixture.bridge_request(None)
    pipeline=HistoricalMarketDataPipeline(query_client=object(),cache_reader=object())
    with pytest.raises(ValueError,match='native_bar_coverage_unknown'):
        await pipeline.prepare(request,[('MNQ','5m')],require_complete_coverage=True)
    assert not pipeline._active_preparations
