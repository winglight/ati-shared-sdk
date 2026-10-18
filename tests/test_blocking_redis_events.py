import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.server.websocket import forward_redis_events


def transport():
    queue = asyncio.Queue()
    pubsub = SimpleNamespace(psubscribe=AsyncMock(), punsubscribe=AsyncMock(), close=AsyncMock())
    async def get_message(**kwargs):
        assert kwargs['timeout'] is None
        return await queue.get()
    pubsub.get_message = AsyncMock(side_effect=get_message)
    manager = SimpleNamespace(get_pubsub_client=AsyncMock(return_value=SimpleNamespace(pubsub=lambda:pubsub)))
    return manager, pubsub, queue


@pytest.mark.asyncio
async def test_websocket_forwarder_blocks_once_and_stop_interrupts_idle_read():
    manager, pubsub, _ = transport()
    stop = asyncio.Event()
    hub = SimpleNamespace(broadcast=AsyncMock())
    task = asyncio.create_task(forward_redis_events(manager, hub, ['events'], stop_event=stop, listen_timeout=.001))
    await asyncio.sleep(.025)
    pubsub.get_message.assert_awaited_once()
    hub.broadcast.assert_not_awaited()
    stop.set()
    await asyncio.wait_for(task, 1)
    pubsub.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_websocket_handler_failure_keeps_subscription_and_waits_for_next_event():
    manager, pubsub, queue = transport()
    stop = asyncio.Event()
    hook = AsyncMock(side_effect=[ValueError('invalid event'), None])
    async def broadcast(*args):
        stop.set()
    hub = SimpleNamespace(broadcast=AsyncMock(side_effect=broadcast))
    queue.put_nowait({'channel':b'events','data':b'{"value":1}'})
    queue.put_nowait({'channel':b'events','data':b'{"value":2}'})
    await asyncio.wait_for(forward_redis_events(manager, hub, ['events'], stop_event=stop, event_hook=hook), 1)
    pubsub.psubscribe.assert_awaited_once()
    assert hook.await_count == 2
    hub.broadcast.assert_awaited_once_with('events', {'value':2})


@pytest.mark.asyncio
async def test_websocket_subscription_refusal_never_reconnects():
    manager, pubsub, _ = transport()
    pubsub.psubscribe.side_effect = ValueError('invalid subscription')
    await asyncio.wait_for(forward_redis_events(manager, SimpleNamespace(broadcast=AsyncMock()), ['events']), 1)
    manager.get_pubsub_client.assert_awaited_once()


@pytest.mark.asyncio
async def test_pubsub_bad_payload_does_not_reopen_native_stream():
    async def listen():
        yield {'type':'message','data':b'bad'}
        yield {'type':'message','data':b'good'}
    pubsub = SimpleNamespace(subscribe=AsyncMock(), unsubscribe=AsyncMock(), close=AsyncMock(), listen=Mock(side_effect=listen))
    manager = SimpleNamespace(get_pubsub_client=AsyncMock(return_value=SimpleNamespace(pubsub=lambda:pubsub)),
                              close_pubsub_client=AsyncMock())
    channel = PubSubChannel(manager, heartbeat_interval=0)
    channel._decoder = Mock(side_effect=[ValueError('malformed payload'), {'value':2}])
    listener = await channel.listen('events')
    try:
        assert await asyncio.wait_for(anext(listener), 1) == {'value':2}
        pubsub.listen.assert_called_once()
        pubsub.subscribe.assert_awaited_once()
    finally:
        await listener.aclose()


@pytest.mark.asyncio
async def test_redis_response_rejection_is_not_classified_as_connection_failure():
    from redis.exceptions import ResponseError
    async def listen():
        raise ResponseError('subscription denied')
        yield
    pubsub = SimpleNamespace(subscribe=AsyncMock(), unsubscribe=AsyncMock(), close=AsyncMock(), listen=Mock(side_effect=listen))
    manager = SimpleNamespace(get_pubsub_client=AsyncMock(return_value=SimpleNamespace(pubsub=lambda:pubsub)),
                              close_pubsub_client=AsyncMock(), ensure_connected=AsyncMock())
    channel = PubSubChannel(manager, heartbeat_interval=0)
    listener = await channel.listen('events')
    with pytest.raises(ResponseError, match='denied'):
        await asyncio.wait_for(anext(listener), 1)
    manager.ensure_connected.assert_not_awaited()
    pubsub.listen.assert_called_once()


@pytest.mark.asyncio
async def test_event_bus_rejected_source_does_not_schedule_retry():
    from ati_shared_sdk.data_layer.redis_manager import _RedisEventBus
    pubsub = SimpleNamespace(listen=AsyncMock(side_effect=ValueError('invalid source')))
    bus = _RedisEventBus(pubsub)
    await bus._start_listener('test', 'events', Mock())
    task = bus._tasks['test']
    await asyncio.wait_for(task, 1)
    pubsub.listen.assert_awaited_once()
