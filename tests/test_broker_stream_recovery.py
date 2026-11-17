import asyncio
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk.errors import is_transport_failure
from ati_shared_sdk.common.broker.client import BrokerRunnerClient, _RemoteStream
from ati_shared_sdk.common.broker.errors import BrokerConnectionError, BrokerError


class BlockingListener:
    def __init__(self):
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.aclose = AsyncMock()

    async def __anext__(self):
        self.entered.set()
        try:
            await asyncio.Future()
        finally:
            self.cancelled.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,reconnect", [
    (BrokerError("owner lost", code="broker_stream_owner_not_found"), True),
    (BrokerConnectionError("runner disconnected"), True),
    (BrokerError("permission denied", code="market_data_permission_denied"), False),
])
async def test_heartbeat_failure_wakes_blocked_reader_and_always_cleans_up(error, reconnect):
    client = BrokerRunnerClient(object())
    client._post = AsyncMock(side_effect=error)
    client._delete = AsyncMock()
    listener = BlockingListener()
    stream = _RemoteStream(client=client, stream_id="lost-stream", req_id=1,
        listener=listener, item_cls=None, owner_id="existing-owner", heartbeat_timeout_seconds=90)
    stream._heartbeat_interval = .001
    reader = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(listener.entered.wait(), 1)
        with pytest.raises(BrokerError) as caught:
            await asyncio.wait_for(reader, 1)
        assert caught.value.code == error.code
        assert is_transport_failure(caught.value) is reconnect
        assert listener.cancelled.is_set()
    finally:
        await stream.aclose()
    listener.aclose.assert_awaited_once()
    client._delete.assert_awaited_once_with("/broker/streams/lost-stream")
    assert stream._heartbeat_task is None


@pytest.mark.asyncio
async def test_cancelled_reader_does_not_leave_a_redis_read_task_running():
    client = BrokerRunnerClient(object())
    client._post = AsyncMock()
    client._delete = AsyncMock()
    listener = BlockingListener()
    stream = _RemoteStream(client=client, stream_id="stream", req_id=1,
        listener=listener, item_cls=None, owner_id="owner", heartbeat_timeout_seconds=90)
    reader = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(listener.entered.wait(), 1)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        assert listener.cancelled.is_set()
    finally:
        await stream.aclose()
    listener.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_lost_during_initial_activation_requests_stream_reconnect():
    client = BrokerRunnerClient(object())
    listener = BlockingListener()
    client._pubsub = type("PubSub", (), {"listen": AsyncMock(return_value=listener)})()
    client._post = AsyncMock(side_effect=BrokerError("lost", code="broker_stream_owner_not_found"))
    client._delete = AsyncMock()
    with pytest.raises(BrokerError) as caught:
        await client._remote_stream({"stream_id":"stream", "channel":"channel",
            "owner_id":"owner", "activation_required":True}, None)
    assert is_transport_failure(caught.value)
    listener.aclose.assert_awaited_once()
    client._delete.assert_awaited_once_with("/broker/streams/stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["listen", "activation"])
async def test_cancelled_stream_setup_releases_its_native_owner(phase):
    entered = asyncio.Event()
    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    client = BrokerRunnerClient(object())
    listener = BlockingListener()
    client._pubsub = type("PubSub", (), {"listen": AsyncMock(
        side_effect=blocked if phase == "listen" else None,
        return_value=listener,
    )})()
    client._post = AsyncMock(side_effect=blocked if phase == "activation" else None)
    client._delete = AsyncMock()
    task = asyncio.create_task(client._remote_stream({
        "stream_id": "setup-stream", "channel": "channel", "owner_id": "owner", "activation_required": True,
    }, None))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client._delete.assert_awaited_once_with("/broker/streams/setup-stream")
    assert listener.aclose.await_count == (phase == "activation")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_pubsub", [False, True])
async def test_listener_setup_failure_deletes_the_already_created_stream(missing_pubsub):
    client = BrokerRunnerClient(object())
    client._delete = AsyncMock()
    client._pubsub = None if missing_pubsub else type("PubSub", (), {
        "listen": AsyncMock(side_effect=BrokerConnectionError("listener unavailable"))
    })()
    with pytest.raises(BrokerConnectionError):
        await client._remote_stream({"stream_id": "unheard", "channel": "channel"}, None)
    client._delete.assert_awaited_once_with("/broker/streams/unheard")
