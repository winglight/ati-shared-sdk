import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.queue_manager import QueueSettings, QueueWorker, TaskQueue


@pytest.mark.asyncio
async def test_idle_worker_blocks_once_and_stop_wakes_without_sentinel():
    queue = TaskQueue(QueueSettings(name='idle'))
    queue.dequeue = AsyncMock(wraps=queue.dequeue)
    handler = AsyncMock()
    worker = QueueWorker(queue, handler, poll_interval=.001)
    await worker.start()
    await asyncio.sleep(.025)
    assert queue.dequeue.await_count == 1
    handler.assert_not_awaited()
    await asyncio.wait_for(worker.stop(), 1)
    assert queue.size() == queue.inflight() == 0


@pytest.mark.asyncio
async def test_queue_notifies_depth_and_ack_without_idle_sampling():
    queue = TaskQueue(QueueSettings(name='changes'))
    observed = []
    unsubscribe = queue.observe(lambda q: observed.append((q.size(), q.inflight())))
    message = await queue.enqueue({'value':1})
    assert await queue.dequeue() is message
    await queue.ack(message.id)
    assert observed == [(0,0),(1,0),(0,1),(0,0)]
    unsubscribe()
    await queue.enqueue({'value':2})
    assert len(observed) == 4


@pytest.mark.asyncio
async def test_blocked_consumer_wakes_at_actual_inflight_visibility_deadline():
    queue = TaskQueue(QueueSettings(name='visibility', visibility_timeout=timedelta(seconds=.04)))
    message = await queue.enqueue({'value':1})
    assert await queue.dequeue() is message
    waiter = asyncio.create_task(queue.dequeue())
    await asyncio.sleep(.01)
    assert not waiter.done()
    assert await asyncio.wait_for(waiter, 1) is message
    assert message.attempts == 2
    await queue.ack(message.id)


@pytest.mark.asyncio
async def test_cancelling_waiter_does_not_lose_next_message():
    queue = TaskQueue(QueueSettings(name='cancellation'))
    waiting = asyncio.create_task(queue.dequeue())
    await asyncio.sleep(0)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    message = await queue.enqueue({'value':1})
    assert await asyncio.wait_for(queue.dequeue(), 1) is message
    await queue.ack(message.id)


@pytest.mark.asyncio
async def test_stop_finishes_current_handler_then_releases_worker():
    queue = TaskQueue(QueueSettings(name='graceful-stop'))
    entered, release = asyncio.Event(), asyncio.Event()
    async def handler(message):
        entered.set()
        await release.wait()
    await queue.enqueue({'value':1})
    worker = QueueWorker(queue, handler)
    await worker.start()
    await entered.wait()
    stopping = asyncio.create_task(worker.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await asyncio.wait_for(stopping, 1)
    assert queue.inflight() == queue.size() == 0
