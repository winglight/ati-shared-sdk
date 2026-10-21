"""Cold concurrent service reads share a completed discovery observation."""
import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.discovery import ServiceEndpointResolver, ServiceInstance


@pytest.mark.asyncio
@pytest.mark.parametrize('retain_last_known', [False, True])
async def test_cold_concurrent_consumers_wait_for_the_same_discovered_endpoint(retain_last_known):
    started,release=asyncio.Event(),asyncio.Event()
    async def discover(name):
        started.set()
        await release.wait()
        return ServiceInstance(name=name,url='http://native-market:8000')
    lookup=AsyncMock(side_effect=discover)
    resolver=ServiceEndpointResolver(None,'market-data',resolver=lookup,retain_last_known=retain_last_known)
    first=asyncio.create_task(resolver.resolve())
    await started.wait()
    others=[asyncio.create_task(resolver.resolve()) for _ in range(12)]
    try:
        for _ in range(5):await asyncio.sleep(0)
        assert all(not task.done() for task in others)
    finally:
        release.set()
    assert await asyncio.gather(first,*others)==['http://native-market:8000']*13
    lookup.assert_awaited_once_with('market-data')


@pytest.mark.asyncio
async def test_a_real_negative_result_remains_cached_but_forced_lookup_is_not_a_cached_none():
    started,release=asyncio.Event(),asyncio.Event()
    async def found(name):
        started.set()
        await release.wait()
        return ServiceInstance(name=name,url='http://registered:8000')
    lookup=AsyncMock(return_value=None)
    resolver=ServiceEndpointResolver(None,'market-data',resolver=lookup)
    assert await resolver.resolve() is None
    assert await resolver.resolve() is None
    lookup.assert_awaited_once()
    lookup.side_effect=found
    forced=asyncio.create_task(resolver.refresh(force=True))
    await started.wait()
    follower=asyncio.create_task(resolver.resolve())
    try:
        for _ in range(5):await asyncio.sleep(0)
        assert not follower.done()
    finally:
        release.set()
    assert await asyncio.gather(forced,follower)==['http://registered:8000']*2
    assert lookup.await_count==2


@pytest.mark.asyncio
async def test_local_and_cloud_http_consumers_do_not_invent_endpoints_on_cold_discovery():
    import httpx
    from ati_shared_sdk.shared.service_config import ServiceConfigResolver
    from ati_shared_sdk.common.options.service_http import OptionServiceHttpClient
    started,release=asyncio.Event(),asyncio.Event()
    async def lookup(name):
        started.set();await release.wait()
        return ServiceInstance(name=name,url='http://discovered:8000')
    discovery=N(get_service=AsyncMock(side_effect=lookup))
    resolver=ServiceConfigResolver('market-data',discovery=discovery)
    native=[]
    async def transport(request):
        native.append(str(request.url))
        return httpx.Response(200,json={'source':'native-fixture'})
    http=httpx.AsyncClient(transport=httpx.MockTransport(transport))
    consumer=OptionServiceHttpClient('',service_token='synthetic-only',client=http,
        base_url_resolver=resolver.endpoint.resolve)
    async def request():return await consumer._response('/internal/read',N(model_dump=lambda **kw:{},broker='ALPACA',environment='PAPER',account_id='fixture'))
    first=asyncio.create_task(request());await started.wait()
    second=asyncio.create_task(request())
    for _ in range(5):await asyncio.sleep(0)
    release.set()
    try:
        assert await asyncio.gather(first,second)==[{'source':'native-fixture'}]*2
        assert len(native)==2 and all(url.startswith('http://discovered:8000/internal/read') for url in native)
    finally:await http.aclose()
