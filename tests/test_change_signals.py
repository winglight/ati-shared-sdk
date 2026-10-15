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
