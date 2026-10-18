import asyncio
from unittest.mock import Mock
import httpx
import pytest
from ati_shared_sdk.common.runtime_control import DockerRuntimeController


@pytest.mark.asyncio
async def test_native_events_use_one_stream_without_idle_timeout(monkeypatch):
    calls, queue = [], asyncio.Queue()
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield await queue.get()
    def handle(request):
        calls.append(request)
        return httpx.Response(200, stream=Stream())
    real = httpx.AsyncClient
    def client(**kwargs):
        kwargs['transport'] = httpx.MockTransport(handle)
        return real(**kwargs)
    monkeypatch.setattr(httpx, 'AsyncClient', client)
    connected = Mock()
    stream = DockerRuntimeController(host='http://isolated.invalid').stream_events(on_connected=connected)
    next_event = asyncio.create_task(anext(stream))
    for _ in range(20): await asyncio.sleep(0)
    assert len(calls) == connected.call_count == 1
    assert calls[0].extensions['timeout']['read'] is None
    assert not next_event.done()
    queue.put_nowait(b'{"Action":"die","Actor":{"Attributes":{"name":"synthetic"}}}\n')
    assert (await next_event)['Action'] == 'die'
    await stream.aclose()


@pytest.mark.asyncio
async def test_rejected_docker_subscription_is_not_retried(monkeypatch):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(403)
    real = httpx.AsyncClient
    def client(**kwargs):
        kwargs['transport'] = httpx.MockTransport(handle)
        return real(**kwargs)
    monkeypatch.setattr(httpx, 'AsyncClient', client)
    with pytest.raises(httpx.HTTPStatusError):
        await anext(DockerRuntimeController(host='http://isolated.invalid').stream_events())
    assert len(calls) == 1
