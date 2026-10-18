import asyncio
import json

import httpx
import pytest

from ati_shared_sdk.common.options.exchange_client import OptionExchangeClient
from ati_shared_sdk.common.options.errors import OptionDomainError


class PushBody(httpx.AsyncByteStream):
    def __init__(self):
        self.queue, self.closed = asyncio.Queue(), False
    async def __aiter__(self):
        while True:
            yield await self.queue.get()
    async def aclose(self):
        self.closed = True


def frame(**updates):
    value = dict(schema='option.exchange-event/v1', type='exchange.resync', cursor='signed-cursor',
        instance_id='installation', environment='LIVE', reason='CONNECTED', as_of='2026-10-15T20:00:00Z')
    value.update(updates)
    return ('id: '+value['cursor']+'\nevent: '+value['type']+'\ndata: '+json.dumps(value)+'\n\n').encode()


@pytest.mark.asyncio
async def test_exchange_stream_is_one_authenticated_blocking_request_with_original_cursor():
    body, requests = PushBody(), []
    def respond(request):
        requests.append(request)
        assert request.headers['authorization'] == 'Bearer fixture'
        assert request.headers['accept'] == 'text/event-stream'
        assert request.headers['last-event-id'] == 'opaque-old-cursor'
        assert request.extensions['timeout']['read'] is None
        return httpx.Response(200, headers={'content-type':'text/event-stream'}, stream=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = OptionExchangeClient('http://cloud', pairing_token='fixture', client=http)
        source = client.exchange_events(cursor='opaque-old-cursor', instance_id='installation', environment='LIVE')
        pending = asyncio.create_task(anext(source))
        try:
            await asyncio.sleep(0)
            assert len(requests) == 1 and not pending.done()
            await body.queue.put(b': keepalive\n\n'+frame())
            event = await asyncio.wait_for(pending, 1)
            assert event.cursor == 'signed-cursor' and event.reason == 'CONNECTED'
            pending = asyncio.create_task(anext(source))
            for _ in range(20):
                await asyncio.sleep(0)
            assert len(requests) == 1 and not pending.done()
            await body.queue.put(frame(type='exchange.closed', reason='PAIRING_REVOKED', code='EXCHANGE_PAIRING_REQUIRED'))
            assert (await asyncio.wait_for(pending, 1)).type == 'exchange.closed'
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await source.aclose()
    assert body.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('wrong', ['scope', 'cursor', 'schema', 'status'])
async def test_exchange_stream_rejects_wrong_scope_malformed_data_or_revoked_pairing(wrong):
    raw = frame(instance_id='another') if wrong == 'scope' else frame()
    if wrong == 'cursor': raw = raw.replace(b'id: signed-cursor', b'id: different')
    if wrong == 'schema': raw = raw.replace(b'option.exchange-event/v1', b'unknown/v1')
    def respond(request):
        return httpx.Response(401 if wrong == 'status' else 200, headers={'content-type':'text/event-stream'}, content=raw)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        source = OptionExchangeClient('http://cloud', pairing_token='fixture', client=http).exchange_events(
            instance_id='installation', environment='LIVE')
        with pytest.raises(OptionDomainError):
            await anext(source)
        await source.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('status,reconnect',[(502,True),(503,True),(504,True),(500,False),(429,False),(401,False),(403,False)])
async def test_upstream_restart_recovers_transport_but_pairing_and_business_errors_do_not_retry(status,reconnect):
    from ati_shared_sdk.common.event_consumers import transport_failure
    calls=[]
    def respond(request):
        calls.append(request)
        return httpx.Response(status)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        source=OptionExchangeClient('http://cloud',pairing_token='fixture',client=http).exchange_events(
            instance_id='installation',environment='PAPER')
        with pytest.raises(OptionDomainError) as caught:
            await anext(source)
        assert transport_failure(caught.value) is reconnect
        assert len(calls)==1
        await source.aclose()
