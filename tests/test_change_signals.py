import asyncio
from collections import defaultdict

import pytest

from ati_shared_sdk.common.change_signals import ChangeSignals


class Redis:
    def __init__(self):
        self.entries = defaultdict(list)
        self.sequence = defaultdict(int)
        self.changed = asyncio.Condition()
        self.reads = 0
        self.fail_send = False
        self.sending = asyncio.Event()
        self.release_send = asyncio.Event()
        self.release_send.set()

    async def get_client(self):
        return self

    async def xrevrange(self, key, count):
        return self.entries[key][-count:][::-1]

    async def xrange(self, key, *, min, max, count):
        return [entry for entry in self.entries[key] if entry[0] == min][:count]

    async def xadd(self, key, fields, **kwargs):
        self.sending.set()
        await self.release_send.wait()
        if self.fail_send:
            self.fail_send = False
            raise ConnectionError('offline')
        async with self.changed:
            self.sequence[key] += 1
            self.entries[key].append((f'{self.sequence[key]}-0', fields))
            self.changed.notify_all()

    async def xread(self, cursors, *, count, block):
        assert block == 0
        self.reads += 1
        def new_pages():
            pages = []
            for key, cursor in cursors.items():
                after = int(cursor.split('-')[0])
                rows = [entry for entry in self.entries[key] if int(entry[0].split('-')[0]) > after]
                if rows:
                    pages.append((key, rows[:count]))
            return pages

        async with self.changed:
            return await self.changed.wait_for(new_pages)


@pytest.mark.asyncio
async def test_idle_cursor_blocks_and_commit_during_snapshot_is_retained():
    redis = Redis()
    signals = ChangeSignals(redis)
    cursor = await signals.open()
    wait = asyncio.create_task(cursor.wait())
    await asyncio.sleep(0)
    assert redis.reads == 1 and not wait.done()
    signals.notify('options.local', 'alice')
    assert await asyncio.wait_for(wait, 1) == [('runtime.resync', '*'), ('options.local', 'alice')]
    signals.notify('options.local', 'alice')
    await signals._sender
    assert await cursor.wait() == [('options.local', 'alice')]
    await signals.close()


@pytest.mark.asyncio
async def test_concurrent_same_subject_commit_is_not_lost_during_send():
    redis = Redis()
    redis.release_send.clear()
    signals = ChangeSignals(redis)
    cursor = await signals.open()
    signals.notify('options.local', 'alice')
    await redis.sending.wait()
    signals.notify('options.local', 'alice')
    redis.release_send.set()
    await signals._sender
    assert await cursor.wait() == [('runtime.resync', '*'), ('options.local', 'alice'), ('options.local', 'alice')]
    await signals.close()


@pytest.mark.asyncio
async def test_notification_published_before_wait_is_replayed():
    redis = Redis()
    signals = ChangeSignals(redis)
    cursor = await signals.open()
    signals.notify('options.local')
    await signals._sender
    assert await cursor.wait() == [('runtime.resync', '*'), ('options.local', '*')]
    await signals.close()


@pytest.mark.asyncio
async def test_rejected_delivery_retains_work_without_timed_retries():
    from unittest.mock import AsyncMock
    redis = Redis()
    redis.xadd = AsyncMock(side_effect=ValueError('wrong stream configuration'))
    signals = ChangeSignals(redis)
    signals.notify('options.local', 'alice')
    await asyncio.wait_for(signals._sender, 1)
    for _ in range(20):
        await asyncio.sleep(0)
    redis.xadd.assert_awaited_once()
    assert signals._pending == {('options.local', 'alice')}
    # An actual new commit permits one new delivery attempt, preserving hints.
    redis.xadd.side_effect = None
    signals.notify('options.local', 'bob')
    await asyncio.wait_for(signals._sender, 1)
    assert redis.xadd.await_count == 3
    assert not signals._pending
    await signals.close()


@pytest.mark.asyncio
async def test_malformed_pushed_hint_repairs_once_then_blocks_on_same_cursor():
    redis = Redis()
    signals = ChangeSignals(redis)
    await redis.xadd(signals.key, {'topic':'initial', 'subject':'*'})
    cursor = await signals.open()
    await redis.xadd(signals.key, {'topic':'incomplete'})
    assert await cursor.wait() == [('runtime.resync', '*')]
    waiting = asyncio.create_task(cursor.wait())
    await asyncio.sleep(0)
    assert not waiting.done() and redis.reads == 2
    await redis.xadd(signals.key, {'topic':'options.local', 'subject':'alice'})
    assert await asyncio.wait_for(waiting, 1) == [('options.local', 'alice')]
    await signals.close()


@pytest.mark.asyncio
async def test_runtime_reader_waits_for_committed_registry_events_without_publishing_there():
    redis = Redis()
    signals = ChangeSignals(redis, listen_keys=('services:test:changes',))
    registry_key = 'services:test:changes'
    await redis.xadd(registry_key, {'topic': 'service.registry', 'subject': 'screeners'})
    await redis.xadd(signals.key, {'topic': 'initial', 'subject': '*'})
    cursor = await signals.open()
    waiting = asyncio.create_task(cursor.wait())
    await asyncio.sleep(0)
    assert not waiting.done()
    await redis.xadd(registry_key, {'topic': 'service.registry', 'subject': 'strategy-spec'})
    assert await asyncio.wait_for(waiting, 1) == [('service.registry', 'strategy-spec')]

    signals.notify('runner.connection')
    await signals._sender
    assert await cursor.wait() == [('runner.connection', '*')]
    assert len(redis.entries[registry_key]) == 2
    await signals.close()


@pytest.mark.asyncio
async def test_trimmed_registry_stream_requests_resync_without_discarding_runtime_events():
    redis = Redis()
    registry_key = 'services:test:changes'
    signals = ChangeSignals(redis, listen_keys=(registry_key,))
    await redis.xadd(registry_key, {'topic': 'service.registry', 'subject': 'screeners'})
    await redis.xadd(signals.key, {'topic': 'initial', 'subject': '*'})
    cursor = await signals.open()
    redis.entries[registry_key].clear()
    await redis.xadd(registry_key, {'topic': 'service.registry', 'subject': 'strategy-spec'})
    await redis.xadd(signals.key, {'topic': 'runner.connection', 'subject': '*'})
    assert await cursor.wait() == [
        ('runtime.resync', '*'),
        ('runner.connection', '*'),
        ('service.registry', 'strategy-spec'),
    ]
    await signals.close()
