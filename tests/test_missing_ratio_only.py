from datetime import datetime, timedelta, UTC
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.historical_runtime.bar_coverage import evaluate_bar_coverage, validate_bar_coverage, BAR_COVERAGE_POLICY
from ati_shared_sdk.common.market_data.preparation import _validate_no_overnight_coverage, _validate_source_coverage_identity
from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
from ati_shared_sdk.common.market_data.research_coverage import validate_source_bar_coverage

@pytest.mark.parametrize('mode',['backtest','simulation'])
@pytest.mark.parametrize('missing,admitted',[(0,True),(1,True),(2,False)])
def test_exact_threshold_with_tail_gap(mode,missing,admitted):
    row=dict(evaluate_bar_coverage(expected_bars=200,observed_bars=200-missing),datasetKey='MNQ|1m',timeframe='1m',sessions=[{'sessionClose':'2025-03-10T20:00:00Z','missingBarRanges':[{'startTime':'2025-03-10T19:59:00Z','endTime':'2025-03-10T20:00:00Z'}]}])
    if admitted:
        _validate_no_overnight_coverage(row,[1],allow_missing_bars=True)
    else:
        with pytest.raises(ValueError):_validate_no_overnight_coverage(row,[1],allow_missing_bars=True)

@pytest.mark.parametrize('value',[None,{},evaluate_bar_coverage(expected_bars=0,observed_bars=0)])
def test_unknown_is_not_complete(value):
    with pytest.raises((ValueError,TypeError)):
        validate_bar_coverage(value)

@pytest.mark.parametrize('metadata',[None,'old','current'])
def test_catalog_metadata_not_required_for_actual_counts(metadata):
    start=datetime(2025,3,10,13,30,tzinfo=UTC);end=start+timedelta(minutes=200)
    a=SessionCoverageAccumulator(symbol='MNQ',timeframe='1m',instrument_id='future.MNQ',calendar_code='CME_FUTURES',session='RTH',timezone_name='America/New_York',start=start,end=end,source_version=metadata,source_manifest=metadata)
    a.add_timestamps([start+timedelta(minutes=i) for i in range(199)])
    row=a.finalize()
    checked=validate_source_bar_coverage([row],policy=BAR_COVERAGE_POLICY,start=start,end=end)
    assert checked[0]['missingRatio']==0.005


def test_timestamp_references_ignore_catalog_versions_but_keep_payload_checksum():
    from ati_shared_sdk.common.market_data.references import _coverage_references, _PAYLOAD_KEY_PREFIX
    start=datetime(2025,3,10,13,30,tzinfo=UTC);end=start+timedelta(minutes=200)
    ref={'datasetKey':'MNQ|1m','redisKey':_PAYLOAD_KEY_PREFIX+'a'*64,'checksum':'a'*64,'rowCount':199,
         'metadata':{'datasetVersion':'new','manifestHash':'new-hash','chunkStartTime':start.isoformat(),'chunkEndTime':(end-timedelta(minutes=1)).isoformat()}}
    manifest={'startTime':start.isoformat(),'endTime':end.isoformat(),'references':[ref]}
    assert _coverage_references(manifest,dataset_key='MNQ|1m',start=start,end=end,source_version='old',source_manifest='old')==[ref]
    ref['checksum']='corrupt'
    with pytest.raises(ValueError,match='payload key'):
        _coverage_references(manifest,dataset_key='MNQ|1m',start=start,end=end,source_version='old',source_manifest='old')


def test_query_chunks_ignore_catalog_version_mismatch():
    from ati_shared_sdk.common.market_data.query_client import _validate_pinned_chunk
    chunk={'metadata':{'sourceDatasetVersion':'new','sourceManifestHash':'new'},'rowCount':1,'done':True,'nextCursor':None,'datasetKey':'MNQ|1m'}
    session={'sourceDatasetVersions':{'MNQ|1m':'old'},'sourceManifestHashes':{'MNQ|1m':'old'}}
    _validate_pinned_chunk(chunk,session,{'MNQ|1m'})
