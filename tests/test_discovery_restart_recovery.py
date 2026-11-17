"""Exercise real change cursors through Redis disconnect/loading recovery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from redis.exceptions import BusyLoadingError, ConnectionError

from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.common.service_clients import DiscoveredServiceClientBootstrap


@pytest.mark.asyncio
@pytest.mark.parametrize('disconnect_at', ['open', 'wait'])
async def test_restart_reopens_cursor_rebinds_and_resumes_pushed_updates(disconnect_at):
    class RestartingRedis:
        def __init__(self):
            self.opens = 0
            self.reads = 0
            self.cancelled = 0
            self.queue = asyncio.Queue()

        async def get_client(self):
            return self

        async def xrevrange(self, key, *, count):
            self.opens += 1
            if self.opens == 1 and disconnect_at == 'open':
                raise ConnectionError('Connection closed by server.')
            if self.opens == 2:
                raise BusyLoadingError('Redis is loading the dataset in memory')
            return [('1-0', {})]

        async def xread(self, positions, *, count, block):
            self.reads += 1
            assert block == 0
            if self.reads == 1 and disconnect_at == 'wait':
                raise ConnectionError('Connection closed by server.')
            try:
                return await self.queue.get()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise

        async def xrange(self, key, *, min, max, count):
            return [(min, {})]

    redis, updates, logger = RestartingRedis(), [], Mock()
    signals = ChangeSignals(redis, key='fixture:registry:changes')
    bootstrap = DiscoveredServiceClientBootstrap(redis_manager=None, app_state=SimpleNamespace(),
        discovery=SimpleNamespace(), change_signals=signals, retry_interval=0.001,
        on_update=lambda *args: updates.append(args), logger=logger)
    worker = asyncio.create_task(bootstrap.run_forever())

    async def until(predicate):
        async with asyncio.timeout(1):
            while not predicate():
                await asyncio.sleep(0)

    initial = 1 if disconnect_at == 'open' else 2
    try:
        await until(lambda: len(updates) == initial and redis.opens == 3 and redis.reads == initial)
        before = (redis.opens, redis.reads, len(updates))
        for _ in range(30):
            await asyncio.sleep(0)
        assert (redis.opens, redis.reads, len(updates)) == before
        redis.queue.put_nowait([(signals.key, [('2-0', {b'topic': b'service.registry', b'subject': b'orders'})])])
        await until(lambda: len(updates) == initial + 1 and redis.reads == initial + 1)
        assert redis.opens == 3 and logger.exception.call_count == 2
    finally:
        bootstrap.stop()
        await asyncio.wait_for(worker, 1)
    assert redis.cancelled == 1 and worker.exception() is None
