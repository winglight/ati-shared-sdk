"""Exercise the real preparation owner without Redis/network dependencies."""
from __future__ import annotations

import asyncio
import gc
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.market_data.preparation import HistoricalMarketDataPipeline
from ati_shared_sdk.common.market_data.preparation_progress import preparation_observer
from ati_shared_sdk.common.market_data.references import decode_reference_locator


def empty_manifest(datasets, start, end):
    """An explicitly synthetic reference to an empty prepared test payload."""
    return {'startTime': start.isoformat(), 'endTime': end.isoformat(),
            'endExclusive': True, 'references': [
                {'datasetKey': f'{symbol}|{timeframe}', 'redisKey': f'fixture:empty:{symbol}:{timeframe}',
                 'checksum': hashlib.sha256(b'[]').hexdigest(), 'rowCount': 0}
                for symbol, timeframe in datasets]}


class QueryClient:
    def __init__(self):
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.failure = False

    async def prepare_references(self, datasets, **kwargs):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        if self.failure:
            raise ValueError("private source failure")
        return empty_manifest(datasets, kwargs['start'], kwargs['end'])


class EmptyPreparedReader:
    """The query fixture publishes no references and therefore no timestamps."""

    async def iter_timestamp_batches(self, locator, **kwargs):
        yield []


def pipeline_for(client):
    return HistoricalMarketDataPipeline(query_client=client, cache_reader=EmptyPreparedReader())


async def prepare(pipeline, owner, *, snapshots=None, start=None, symbol="MNQ"):
    start = start or datetime(2026, 1, 1, tzinfo=UTC)
    request = SimpleNamespace(start_time=start, end_time=start + timedelta(days=10),
                              market_data_snapshot_locator=None, execution=SimpleNamespace())

    async def report(snapshot):
        if snapshots is not None:
            snapshots.append(snapshot)

    token = preparation_observer.set(report)
    try:
        return await pipeline.prepare(request, [(symbol, "1m")],
                                      require_complete_coverage=True, owner_id=owner)
    finally:
        preparation_observer.reset(token)


async def cancel_waiters(waiters):
    for waiter in waiters:
        waiter.cancel()
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)


@pytest.mark.asyncio
async def test_ten_waiters_share_one_preparation_and_keep_distinct_run_bindings():
    client = QueryClient()
    pipeline = pipeline_for(client)
    snapshots = [[] for _ in range(10)]
    waiters = [asyncio.create_task(prepare(pipeline, f"run-{i}", snapshots=snapshots[i]))
               for i in range(10)]
    await asyncio.wait_for(client.entered.wait(), timeout=2)
    # An event-loop barrier lets all ten join the blocked underlying operation.
    await asyncio.sleep(0)
    assert client.calls == 1
    assert all(rows for rows in snapshots)
    assert len({rows[0]["preparationId"] for rows in snapshots}) == 1
    assert {rows[0]["nativeRunId"] for rows in snapshots} == {f"run-{i}" for i in range(10)}
    assert sum(not rows[0]["sharedPreparation"] for rows in snapshots) == 1
    client.release.set()
    results = await asyncio.gather(*waiters)
    assert len(set(results)) == 1
    assert results[0].startswith("studio-md-ref:v1:")
    coverage = decode_reference_locator(results[0])['nativeObservedBarCoverage']
    assert len(coverage) == 1 and coverage[0]['observedBars'] == 0
    assert coverage[0]['firstBarTime'] is coverage[0]['lastBarTime'] is None
    assert coverage[0]['coverageComplete'] is None
    assert not pipeline._active_preparations


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_all_waiters_cancelled_finish_cleans_owner_and_observes_failure(failure):
    client = QueryClient()
    client.failure = failure
    pipeline = pipeline_for(client)
    loop = asyncio.get_running_loop()
    failures = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: failures.append(context))
    try:
        waiters = [asyncio.create_task(prepare(pipeline, f"run-{i}")) for i in range(3)]
        await asyncio.wait_for(client.entered.wait(), timeout=2)
        await asyncio.sleep(0)
        shared = next(iter(pipeline._active_preparations.values()))
        finished = asyncio.Event()
        shared.add_done_callback(lambda _task: finished.set())
        await cancel_waiters(waiters)
        assert not shared.done()  # Waiter cancellation does not cancel shared work.
        client.release.set()
        await finished.wait()  # Do not await task/result: callback must observe its exception.
        assert not pipeline._active_preparations
        assert shared.done() and not shared.cancelled()
        del shared, waiters
        gc.collect()
        await asyncio.sleep(0)
        assert failures == []
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_abandoned_failed_generation_can_retry_same_key():
    client = QueryClient()
    pipeline = pipeline_for(client)
    client.failure = True
    first = asyncio.create_task(prepare(pipeline, "abandoned"))
    await asyncio.wait_for(client.entered.wait(), timeout=2)
    old = next(iter(pipeline._active_preparations.values()))
    finished = asyncio.Event()
    old.add_done_callback(lambda _task: finished.set())
    await cancel_waiters([first])
    client.release.set()
    await finished.wait()
    assert not pipeline._active_preparations
    client.failure = False
    assert (await prepare(pipeline, "retry")).startswith("studio-md-ref:v1:")
    assert client.calls == 2
    assert not pipeline._active_preparations


@pytest.mark.asyncio
async def test_one_blocked_failing_key_does_not_block_other_key():
    class IndependentClient(QueryClient):
        async def prepare_references(self, datasets, **kwargs):
            if datasets == [("SPY", "1m")]:
                return empty_manifest(datasets, kwargs['start'], kwargs['end'])
            return await super().prepare_references(datasets, **kwargs)

    client = IndependentClient()
    client.failure = True
    pipeline = pipeline_for(client)
    failed = asyncio.create_task(prepare(pipeline, "failing"))
    await asyncio.wait_for(client.entered.wait(), timeout=2)
    assert (await prepare(pipeline, "healthy", symbol="SPY")).startswith("studio-md-ref:v1:")
    assert not failed.done()
    client.release.set()
    with pytest.raises(ValueError, match="private source failure"):
        await failed
    assert not pipeline._active_preparations
    client.failure = False
    assert (await prepare(pipeline, "retry")).startswith("studio-md-ref:v1:")
    assert client.calls == 2
    assert not pipeline._active_preparations


@pytest.mark.asyncio
async def test_old_completion_cannot_delete_replacement_generation():
    client = QueryClient()
    pipeline = pipeline_for(client)
    waiter = asyncio.create_task(prepare(pipeline, "old"))
    await asyncio.wait_for(client.entered.wait(), timeout=2)
    key, old = next(iter(pipeline._active_preparations.items()))
    await cancel_waiters([waiter])
    replacement = asyncio.create_task(asyncio.Event().wait())
    try:
        # Reproduce a replacement already published before a stale completion
        # callback runs; the old callback must not remove this exact new owner.
        pipeline._active_preparations[key] = replacement
        finished = asyncio.Event()
        old.add_done_callback(lambda _task: finished.set())
        client.release.set()
        await finished.wait()
        assert pipeline._active_preparations[key] is replacement
        assert not replacement.done()
    finally:
        replacement.cancel()
        await asyncio.gather(replacement, return_exceptions=True)
        pipeline._active_preparations.clear()


@pytest.mark.asyncio
async def test_underlying_cancellation_cleans_owner_without_callback_error():
    client = QueryClient()
    pipeline = pipeline_for(client)
    waiter = asyncio.create_task(prepare(pipeline, "cancelled-owner"))
    await asyncio.wait_for(client.entered.wait(), timeout=2)
    shared = next(iter(pipeline._active_preparations.values()))
    shared.cancel()
    result, = await asyncio.gather(waiter, return_exceptions=True)
    assert isinstance(result, asyncio.CancelledError)
    assert not pipeline._active_preparations
