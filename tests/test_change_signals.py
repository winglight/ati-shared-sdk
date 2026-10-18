import asyncio

import pytest

from ati_shared_sdk.common.change_signals import ChangeSignals


class Redis:
    def __init__(self):
        self.entries = []
        self.changed = asyncio.Condition()
        self.reads = 0
        self.fail_send = False
        self.sending = asyncio.Event()
        self.release_send = asyncio.Event()
        self.release_send.set()

    async def get_client(self):
        return self

    async def xrevrange(self, key, count):
        return self.entries[-count:][::-1]

    async def xrange(self, key, *, min, max, count):
        return [entry for entry in self.entries if entry[0] == min][:count]

    async def xadd(self, key, fields, **kwargs):
        self.sending.set()
        await self.release_send.wait()
        if self.fail_send:
            self.fail_send = False
            raise ConnectionError('offline')
        async with self.changed:
            self.entries.append((f'{len(self.entries)+1}-0', fields))
            self.changed.notify_all()

    async def xread(self, cursors, *, count, block):
        assert block == 0
        self.reads += 1
        after = int(next(iter(cursors.values())).split('-')[0])
        async with self.changed:
            await self.changed.wait_for(lambda: len(self.entries) > after)
            return [('changes', self.entries[after:after+count])]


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
    await redis.xadd('changes', {'topic':'initial', 'subject':'*'})
    signals = ChangeSignals(redis)
    cursor = await signals.open()
    await redis.xadd('changes', {'topic':'incomplete'})
    assert await cursor.wait() == [('runtime.resync', '*')]
    waiting = asyncio.create_task(cursor.wait())
    await asyncio.sleep(0)
    assert not waiting.done() and redis.reads == 2
    await redis.xadd('changes', {'topic':'options.local', 'subject':'alice'})
    assert await asyncio.wait_for(waiting, 1) == [('options.local', 'alice')]
    await signals.close()
