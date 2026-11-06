from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.historical_runtime.bar_coverage import evaluate_bar_coverage, missing_bar_ranges
from ati_shared_sdk.common.market_data.research_coverage import BAR_COVERAGE_POLICY
from ati_shared_sdk.common.market_data.preparation import refresh_request_research_bar_coverage, _validate_source_coverage_identity

OPEN = datetime(2025, 3, 10, 13, 30, tzinfo=UTC)
CLOSE = OPEN + timedelta(hours=6, minutes=30)
VERSION = "mdv-" + "a" * 20
HASH = "a" * 64


def text(stamp):
    return stamp.isoformat().replace("+00:00", "Z")


def proof(start=OPEN, end=CLOSE, absent=()):
    grid = {OPEN + timedelta(minutes=index) for index in range(390)}
    expected = {stamp for stamp in grid if start <= stamp < end}
    observed = expected - set(absent)
    counts = evaluate_bar_coverage(expected_bars=len(expected), observed_bars=len(observed))
    session = {"date": "2025-03-10", "startTime": text(OPEN), "endTime": text(CLOSE),
               "sessionOpen": text(OPEN), "sessionClose": text(CLOSE), **counts,
               "missingBarRanges": missing_bar_ranges(expected, observed, step=timedelta(minutes=1), session_close=CLOSE)}
    return {**counts, "datasetKey": "MNQ|1m", "symbol": "MNQ", "timeframe": "1m",
            "instrumentId": "future.MNQ", "datasetVersion": VERSION, "manifestHash": HASH,
            "calendar": "CME_FUTURES", "sessionProfile": "CME_MNQ_RTH", "session": "RTH",
            "timezone": "America/New_York", "window": {"startTime": text(start), "endTime": text(end)},
            "sessions": [session]}



def request(mode, start, end):
    return SimpleNamespace(mode=mode, start_time=start, end_time=end, timeframe='1m',
        market_data_snapshot_locator=None, market_data_source_bindings={},
        execution=SimpleNamespace(researchBarCoveragePolicy=BAR_COVERAGE_POLICY,
            researchSourceBarCoverage=[proof()], marketSession='RTH'))

@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['backtest', 'simulation'])
@pytest.mark.parametrize('shrink', [False, True])
async def test_rebuilds_actual_coverage_instead_of_relabeling_old_proof(mode, shrink):
    start, end = (OPEN+timedelta(hours=1), CLOSE-timedelta(hours=1)) if shrink else (OPEN,CLOSE)
    req=request(mode,start,end); old=deepcopy(req.execution.researchSourceBarCoverage)
    fresh=proof(start,end);fresh.update(datasetVersion='mdv-'+'b'*20, manifestHash='b'*64)
    query=SimpleNamespace(market_session_coverage=AsyncMock(return_value={'coverage':[fresh]}))
    result=await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m')])
    assert result==req.execution.researchSourceBarCoverage==[fresh]
    assert old==[proof()]
    assert 'expected_source_identity' not in query.market_session_coverage.call_args.kwargs
    manifest={'references':[{'datasetKey':'MNQ|1m','redisKey':'actual','checksum':'chunk'}],
        'sourceDatasetVersions':{'MNQ|1m':fresh['datasetVersion']},'sourceManifestHashes':{'MNQ|1m':fresh['manifestHash']}}
    _validate_source_coverage_identity(result,manifest)
    manifest['sourceManifestHashes']['MNQ|1m']='changed-during-this-prepare'
    with pytest.raises(ValueError,match='identity mismatch'):
        _validate_source_coverage_identity(result,manifest)

@pytest.mark.asyncio
async def test_real_query_error_is_not_empty_or_reused_old_evidence():
    req=request('simulation',OPEN,CLOSE);old=deepcopy(req.execution.researchSourceBarCoverage)
    query=SimpleNamespace(market_session_coverage=AsyncMock(side_effect=PermissionError('denied')))
    with pytest.raises(PermissionError):
        await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m')])
    assert req.execution.researchSourceBarCoverage==old

@pytest.mark.asyncio
async def test_bad_current_data_does_not_replace_old_request():
    req=request('backtest',OPEN,CLOSE);old=deepcopy(req.execution.researchSourceBarCoverage)
    fresh=proof();fresh['duplicateBars']=1
    query=SimpleNamespace(market_session_coverage=AsyncMock(return_value={'coverage':[fresh]}))
    with pytest.raises(ValueError):
        await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m')])
    assert req.execution.researchSourceBarCoverage==old

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['backtest','simulation'])
@pytest.mark.parametrize('shrink',[False,True])
async def test_higher_context_refreshes_real_prefix_evidence(mode,shrink):
    from ati_shared_sdk.common.market_data.context_coverage import CONTEXT_SOURCE_SEMANTICS, ContextCoverageAccumulator, slice_context_bar_coverage
    from ati_shared_sdk.common.market_data.coverage_contract import validate_prepared_context_history
    from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
    floor=OPEN-timedelta(days=4)
    start,end=(OPEN+timedelta(hours=1),CLOSE-timedelta(hours=1)) if shrink else (OPEN,CLOSE)
    def context(version,hash):
        a=ContextCoverageAccumulator(symbol='MNQ',timeframe='1h',instrument_id='future.MNQ',calendar_code='CME_FUTURES',start=floor,end=CLOSE,source_version=version,source_manifest=hash)
        a.add_timing_rows([{'timestamp':stamp,'availableAt':available,'is_closed':True,'sourceContextSemantics':CONTEXT_SOURCE_SEMANTICS['1h']} for stamp,available in a.grid.items()])
        return slice_context_bar_coverage(a.finalize(),start=start,end=end)
    req=request(mode,start,end);e=req.execution
    e.researchSourceBarCoverage=[dict(proof(start,end),coverageRole='PRIMARY'),context(VERSION,HASH)]
    e.researchDatasetRoles={'MNQ|1m':'PRIMARY','MNQ|1h':'HIGHER_CONTEXT'}
    e.researchContextHistoryRequirements={'MNQ|1h':1}
    e.researchContextEvaluationStartTime=text(start+timedelta(minutes=1))
    e.researchContextSourceWindows={'MNQ|1h':{'startTime':text(floor),'endTime':text(CLOSE)}}
    e.researchContextReadWindows={'MNQ|1h':{'startTime':text(floor),'endTime':text(end)}}
    current=[dict(proof(start,end),coverageRole='PRIMARY'),context('mdv-'+'b'*20,'b'*64)]
    query=SimpleNamespace(market_session_coverage=AsyncMock(return_value={'coverage':current}))
    actual=await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m'),('MNQ','1h')])
    assert actual[1]['manifestHash']=='b'*64
    m={'sourceIdentityPinned':True,'referencePreparationComplete':True,'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION,
       'datasetStartTimes':{'MNQ|1h':text(floor)},'datasetEndTimes':{'MNQ|1h':text(end)},
       'contextReadWindows':e.researchContextReadWindows,'datasetEndExclusive':{'MNQ|1h':True},
       'references':[{'datasetKey':'MNQ|1h','metadata':{'sourceIdentityPinned':True,'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION,
           'sourceDatasetVersion':actual[1]['datasetVersion'],'sourceManifestHash':actual[1]['manifestHash'],
           'chunkStartTime':text(floor),'chunkEndTime':text(end-timedelta(hours=1))}}]}
    validate_prepared_context_history(actual,m,requirements=e.researchContextHistoryRequirements,evaluation_start=e.researchContextEvaluationStartTime)
    m['references'][0]['metadata']['sourceManifestHash']='another-current-source'
    with pytest.raises(ValueError,match='source identity'):
        validate_prepared_context_history(actual,m,requirements=e.researchContextHistoryRequirements,evaluation_start=e.researchContextEvaluationStartTime)

@pytest.mark.asyncio
async def test_context_read_cannot_expand_past_authorized_window_before_query():
    req=request('backtest',OPEN,CLOSE)
    req.execution.researchDataWindow={'startTime':text(OPEN),'endTime':text(CLOSE)}
    req.execution.researchContextSourceWindows={'MNQ|1h':{'startTime':text(OPEN-timedelta(days=1)),'endTime':text(CLOSE)}}
    query=SimpleNamespace(market_session_coverage=AsyncMock())
    with pytest.raises(ValueError,match='context coverage read leaves'):
        await refresh_request_research_bar_coverage(req,query,datasets=[('MNQ','1m')])
    query.market_session_coverage.assert_not_called()

@pytest.mark.asyncio
async def test_public_pipeline_refreshes_before_materializing(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('coverage_pipeline_fixtures',Path(__file__).with_name('test_legacy_identity_only_preparation.py'))
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    module=fixture.load_pipeline_module()
    req=fixture.bridge_request(None);req.start_time=OPEN;req.end_time=CLOSE;req.timeframe='1m'
    req.execution.researchBarCoveragePolicy=BAR_COVERAGE_POLICY
    req.execution.researchSourceBarCoverage=[proof()]
    fresh=dict(proof(),datasetVersion='mdv-'+'c'*20,manifestHash='c'*64)
    query=SimpleNamespace(market_session_coverage=AsyncMock(return_value={'coverage':[fresh]}))
    pipeline=module.HistoricalMarketDataPipeline(query_client=query,cache_reader=object())
    class Observed(Exception):pass
    async def materialize(*args,**kwargs):
        assert req.execution.researchSourceBarCoverage==[fresh]
        raise Observed()
    monkeypatch.setattr(pipeline,'_prepare_with_history',materialize)
    with pytest.raises(Observed):
        await pipeline.prepare(req,[('MNQ','1m')],require_complete_coverage=True)
    query.market_session_coverage.assert_awaited_once()

@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['backtest','simulation'])
async def test_original_command_proof_is_separate_from_actual_prepared_data(mode, monkeypatch):
    import importlib.util
    from pathlib import Path
    from ati_shared_sdk.common.market_data.references import decode_reference_locator
    spec=importlib.util.spec_from_file_location('identity_pipeline_fixtures',Path(__file__).with_name('test_legacy_identity_only_preparation.py'))
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    module=fixture.load_pipeline_module()
    req=fixture.bridge_request(None);req.mode=mode;req.start_time=OPEN;req.end_time=CLOSE;req.timeframe='1m'
    req.execution.researchBarCoveragePolicy=BAR_COVERAGE_POLICY
    original=[proof()];req.execution.researchSourceBarCoverage=deepcopy(original)
    fresh=dict(proof(),datasetVersion='mdv-'+'c'*20,manifestHash='c'*64)
    query=SimpleNamespace(market_session_coverage=AsyncMock(return_value={'coverage':[fresh]}))
    pipeline=module.HistoricalMarketDataPipeline(query_client=query,cache_reader=object())
    raw={'startTime':text(OPEN),'endTime':text(CLOSE),'adjustmentView':'qfq_split',
         'sourceDatasetVersions':{'MNQ|1m':fresh['datasetVersion']},'sourceManifestHashes':{'MNQ|1m':fresh['manifestHash']},
         'references':[{'datasetKey':'MNQ|1m','redisKey':'actual','checksum':'chunk'}]}
    monkeypatch.setattr(pipeline,'_prepare_with_history',AsyncMock(return_value=raw))
    locator=await pipeline.prepare(req,[('MNQ','1m')],require_complete_coverage=True)
    manifest=decode_reference_locator(locator)
    assert manifest['frozenResearchSourceCoverage']==original
    assert req.execution.researchSourceBarCoverage==[fresh]
    assert manifest['sourceDatasetVersions']['MNQ|1m']==fresh['datasetVersion']
    assert 'frozenResearchSourceCoverage' not in raw
    req.execution.researchSourceBarCoverage[0]['datasetVersion']='later'
    assert decode_reference_locator(locator)['frozenResearchSourceCoverage']==original
