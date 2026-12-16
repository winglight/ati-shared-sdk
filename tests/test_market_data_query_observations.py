"""Cache facts survive the real SDK query collection without changing references."""
import asyncio
from datetime import UTC, datetime, timedelta
import pytest

from ati_shared_sdk.common.market_data.query_observations import (
    accumulate_page_observation, owner_page_observation, preparation_cache_outcome)
from ati_shared_sdk.common.market_data.preparation_progress import (
    PreparationProgress, preparation_source_page, preparation_observer, notify_preparation)
from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient


@pytest.mark.asyncio
async def test_research_market_discovery_requests_the_compact_catalog(monkeypatch):
    from unittest.mock import AsyncMock

    client = StudioMarketDataQueryClient(service_secret="fixture")
    request = AsyncMock(return_value={"coverage": [{
        "instrumentId": "future.MNQ", "symbol": "MNQ", "timeframe": "1m",
        "status": "ready", "rowCount": 10,
    }]})
    monkeypatch.setattr(client, "_request", request)

    assert await client.supported_research_markets() == [
        {"assetClass": "future", "symbols": ["MNQ"], "timeframes": ["1m"]},
    ]
    request.assert_awaited_once_with(
        "GET", "/internal/catalog/summary", params={"view": "research_capabilities"},
    )


def test_owner_cache_hit_never_reuses_old_materialization_io_counters():
    chunk = {"datasetKey":"SPY|1m","cacheHit":True,"metadata":{
        "sourceIdentityPinned":True,"scannedRows":500,"decodedRows":500}}
    out = owner_page_observation(chunk,.1)
    assert out["cacheOutcome"] == "HIT" and out["scannedRows"] == out["decodedRows"] == 0
    assert chunk["metadata"]["scannedRows"] == 500


def test_owner_miss_reports_only_existing_pinned_physical_counters():
    out = owner_page_observation({"datasetKey":"SPY|1m","metadata":{
        "sourceIdentityPinned":True,"scannedRows":12,"decodedRows":6}},.2)
    assert out["cacheOutcome"] == "MISS" and out["scannedRows"] == 12 and out["decodedRows"] == 6
    unpinned = owner_page_observation({"datasetKey":"SPY|1m","metadata":{}},.2)
    assert unpinned["scannedRows"] is None and unpinned["decodedRows"] is None
    terminal = owner_page_observation({"datasetKey":""},.1)
    assert terminal["cacheOutcome"] == "NO_SOURCE_READ" and terminal["scannedRows"] == 0


@pytest.mark.parametrize("bad", [None,{},{"schemaVersion":"future"},[]])
def test_old_or_unknown_owner_observations_remain_unknown(bad):
    stats = accumulate_page_observation(None,bad)
    assert stats["unknownPages"] == 1 and stats["ownerSeconds"] is None
    assert preparation_cache_outcome(stats) == "UNKNOWN"


@pytest.mark.parametrize('bad',[None,[],{},['HIT']])
def test_recognized_schema_with_malformed_outcome_is_unknown(bad):
    stats = accumulate_page_observation(None,{
        'schemaVersion':'market-data-page-observation.v1','cacheOutcome':bad})
    assert stats['unknownPages'] == 1 and stats['scannedRows'] is None


@pytest.mark.parametrize("bad", [-1,True,float("nan"),float("inf"),10**400])
def test_malformed_measurements_do_not_raise_or_claim_zero(bad):
    observation = owner_page_observation({"datasetKey":"SPY|1m","metadata":{
        "sourceIdentityPinned":True,"scannedRows":bad,"decodedRows":bad}},bad)
    stats = accumulate_page_observation(None,observation)
    assert stats["ownerSeconds"] is None and stats["scannedRows"] is None


def test_snapshot_accumulation_is_owned_and_classifies_mixed_cache():
    first = accumulate_page_observation(None,owner_page_observation({"datasetKey":"SPY|1m",
        "cacheHit":True},.1))
    second = accumulate_page_observation(first,owner_page_observation({"datasetKey":"SPY|1m",
        "metadata":{"sourceIdentityPinned":True,"scannedRows":10,"decodedRows":10}},.2))
    assert first["pages"] == 1 and second["pages"] == 2
    assert preparation_cache_outcome(first) == "ALL_PAGES_HIT"
    assert preparation_cache_outcome(second) == "MIXED"
    assert second["scannedRows"] == 10


def test_counter_and_duration_overflow_become_unknown():
    observation = owner_page_observation({'datasetKey':'SPY|1m','metadata':{
        'sourceIdentityPinned':True,'scannedRows':2**63-1,'decodedRows':2**63-1}},1e308)
    stats = accumulate_page_observation(None,observation)
    stats = accumulate_page_observation(stats,observation)
    assert stats['scannedRows'] is None and stats['ownerSeconds'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('malformed_outcome',[None,[],{}])
async def test_query_client_telemetry_is_passive_and_never_enters_reference_identity(malformed_outcome):
    client = StudioMarketDataQueryClient(service_secret="fixture")
    start = datetime(2026,1,1,tzinfo=UTC)
    cache_hit = False
    async def request(method,path,**kwargs):
        if path == "/internal/query/sessions":
            return {"sessionId":"session","cursor":"cursor"}
        if path.endswith("/chunks/next"):
            result = {"datasetKey":"SPY|1m","chunkId":"chunk","rowCount":1,
                "redisKey":"same-key","checksum":"same-checksum","metadata":{},
                "done":True,"nextCursor":None}
            result["queryPerformance"] = owner_page_observation({
                "datasetKey":"SPY|1m","cacheHit":cache_hit,
                "metadata":{"sourceIdentityPinned":True,"scannedRows":1,"decodedRows":1}},.1)
            if malformed_outcome is not None:
                result['queryPerformance']['cacheOutcome'] = malformed_outcome
            return result
        return {}
    client._request = request
    async def prepare():
        progress = PreparationProgress()
        manifest = await progress.run(client.prepare_references([("SPY","1m")],
            start=start,end=start+timedelta(days=1)))
        return manifest,progress.snapshot
    cold,cold_observation = await prepare()
    cache_hit = True
    hot,hot_observation = await prepare()
    assert cold == hot
    assert "queryPerformance" not in cold and "sourcePageObservations" not in cold
    if malformed_outcome is None:
        assert cold_observation["sourcePageObservations"]["scannedRows"] == 1
        assert hot_observation["sourcePageObservations"]["scannedRows"] == 0
        assert preparation_cache_outcome(hot_observation["sourcePageObservations"]) == "ALL_PAGES_HIT"
    else:
        assert cold_observation['sourcePageObservations']['unknownPages'] == 1
        assert hot_observation['sourcePageObservations']['scannedRows'] is None
    assert cold_observation["preparationOutcome"] == hot_observation["preparationOutcome"] == "SUCCEEDED"
    assert cold_observation["preparationElapsedSeconds"] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel",[False,True])
async def test_preparation_elapsed_is_finalized_on_failure_or_cancellation(cancel):
    progress = PreparationProgress()
    async def fail():
        if cancel:
            raise asyncio.CancelledError()
        raise ValueError("fixture")
    with pytest.raises(asyncio.CancelledError if cancel else ValueError):
        await progress.run(fail())
    assert progress.snapshot["preparationOutcome"] == ("CANCELLED" if cancel else "FAILED")
    assert progress.snapshot["preparationElapsedSeconds"] >= 0


@pytest.mark.asyncio
async def test_optional_observer_cannot_mutate_shared_source_observations():
    progress = PreparationProgress()
    async def observe(snapshot):
        snapshot["sourcePageObservations"]["scannedRows"] = 999
    async def operation():
        preparation_source_page(owner_page_observation({"datasetKey":"SPY|1m","cacheHit":True},.1))
        token = preparation_observer.set(observe)
        try:
            await notify_preparation(progress.snapshot)
        finally:
            preparation_observer.reset(token)
    await progress.run(operation())
    assert progress.snapshot["sourcePageObservations"]["scannedRows"] == 0

