import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.change_workers import notifying_sessions, notify_committed, run_change_worker
from ati_shared_sdk.database.engine import AsyncSession


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opens = 0
        self.notify = Mock()
    async def open(self):
        self.opens += 1
        return self
    async def wait(self):
        return await self.queue.get()


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_transaction_publisher_is_inherited_and_only_notifies_after_commit():
    signals = Signals()
    transaction = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock(), close=AsyncMock())
    session = AsyncSession(transaction)
    factory = notifying_sessions(lambda: session, signals)
    async with factory() as current:
        notify_committed(current, 'orders.options.dispatch', 'account')
        signals.notify.assert_not_called()
    transaction.commit.assert_awaited_once()
    signals.notify.assert_called_once_with('orders.options.dispatch', 'account')
    assert session._change_signals is None


@pytest.mark.asyncio
async def test_rollback_never_signals_and_unconfigured_factory_is_unchanged():
    signals = Signals()
    transaction = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock(), close=AsyncMock())
    session = AsyncSession(transaction)
    factory = lambda: session
    assert notifying_sessions(factory, None) is factory
    with pytest.raises(ValueError):
        async with notifying_sessions(factory, signals)() as current:
            notify_committed(current, 'orders.options.dispatch', 'account')
            raise ValueError('reject command')
    transaction.rollback.assert_awaited_once()
    signals.notify.assert_not_called()


@pytest.mark.asyncio
async def test_worker_blocks_between_relevant_events_and_resyncs_without_retrying_business_failure():
    signals, process, logger = Signals(), AsyncMock(), Mock()
    worker = asyncio.create_task(run_change_worker(signals, process, topics={'command'}, logger=logger,
                                                   registry_services={'broker-runner'}))
    try:
        await until(lambda: process.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert process.await_count == signals.opens == 1
        signals.queue.put_nowait([('own.output', 'account'), ('service.registry', 'unrelated')])
        for _ in range(20):
            await asyncio.sleep(0)
        assert process.await_count == 1
        process.side_effect = ValueError('business proof unavailable')
        signals.queue.put_nowait([('command', 'account')])
        await until(lambda: process.await_count == 2)
        process.assert_awaited_with({'account'})
        for _ in range(20):
            await asyncio.sleep(0)
        assert process.await_count == 2 and signals.opens == 1
        process.side_effect = None
        signals.queue.put_nowait([('runtime.resync', '*')])
        await until(lambda: process.await_count == 3)
        process.assert_awaited_with(None)
        signals.queue.put_nowait([('service.registry', 'broker-runner')])
        await until(lambda: process.await_count == 4)
        process.assert_awaited_with(None)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('fail_at', ['open', 'wait'])
async def test_source_business_rejection_never_reconnects_or_replays(fail_at):
    signals, process = Signals(), AsyncMock()
    setattr(signals, fail_at, AsyncMock(side_effect=ValueError('invalid stream configuration')))
    await asyncio.wait_for(run_change_worker(signals, process, topics={'command'}, logger=Mock()), 1)
    getattr(signals, fail_at).assert_awaited_once()
    assert process.await_count == (1 if fail_at == 'wait' else 0)
