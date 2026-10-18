import asyncio
from unittest.mock import Mock
import pytest
from ati_shared_sdk.common.event_consumers import consume_events, transport_failure


class Listener:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.closed = False
    def __aiter__(self): return self
    async def __anext__(self): return await self.queue.get()
    async def aclose(self): self.closed = True


@pytest.mark.asyncio
async def test_handler_business_error_keeps_same_subscription_and_waits_for_next_event():
    listener = Listener()
    opens, received = [], []
    class Channel:
        async def listen(self, topic):
            opens.append(topic)
            return listener
    async def handle(value):
        received.append(value)
        if value == 'invalid': raise ValueError('business refusal')
    task = asyncio.create_task(consume_events(Channel(), 'own', handle, logger=Mock()))
    listener.queue.put_nowait('invalid')
    for _ in range(20): await asyncio.sleep(0)
    assert opens == ['own'] and received == ['invalid']
    listener.queue.put_nowait('valid')
    for _ in range(20): await asyncio.sleep(0)
    assert opens == ['own'] and received == ['invalid', 'valid']
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert listener.closed


@pytest.mark.asyncio
async def test_subscription_business_refusal_does_not_reconnect():
    calls = []
    class Channel:
        async def listen(self, topic):
            calls.append(topic)
            raise ValueError('invalid subscription')
    await consume_events(Channel(), 'own', None, logger=Mock())
    assert calls == ['own']


@pytest.mark.asyncio
async def test_transport_failure_reconnects_without_running_a_business_read():
    listener, calls = Listener(), []
    class Channel:
        async def listen(self, topic):
            calls.append(topic)
            if len(calls) == 1: raise ConnectionError('network lost')
            return listener
    task = asyncio.create_task(consume_events(Channel(), 'own', None, logger=Mock(), reconnect_delay=.001))
    async with asyncio.timeout(1):
        while len(calls) < 2: await asyncio.sleep(.001)
    assert calls == ['own', 'own']
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert listener.closed


def test_nested_network_failure_is_transport_but_business_error_is_not():
    assert not transport_failure(ValueError('no data'))
    try:
        try: raise ConnectionError('closed')
        except ConnectionError as cause: raise RuntimeError('subscription failed') from cause
    except RuntimeError as error:
        assert transport_failure(error)
