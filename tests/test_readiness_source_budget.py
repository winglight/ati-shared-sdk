import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from ati_shared_sdk.common.service_client_retry import await_service_readiness
from ati_shared_sdk.common.strategy_orders_api import (
    AsyncOrdersClient,
    OrdersClientResponseError,
    OrdersClientUnavailable,
)


@pytest.mark.asyncio
async def test_degraded_readiness_is_observed_once_per_actual_request_without_scheduled_probe():
    refresh,probe = AsyncMock(),AsyncMock(side_effect=[False,True])
    args = dict(ready_until=0,refresh_base_url=refresh,probe_ready=probe,readiness_max_wait=60,
        readiness_retry_backoff=.01,readiness_cache_ttl=5,unavailable_error_factory=lambda:RuntimeError('degraded'))
    with pytest.raises(RuntimeError,match='degraded'):
        await asyncio.wait_for(await_service_readiness(**args),.1)
    await asyncio.sleep(.03)
    assert probe.await_count == refresh.await_count == 1
    assert await await_service_readiness(**args) > 0
    assert probe.await_count == 2


@pytest.mark.asyncio
async def test_order_listing_uses_the_snapshot_response_and_leaves_writes_gated():
    requests = []
    snapshot = {"items": [{"id": 41, "status": "Submitted"}], "page": 2}

    def handle(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "degraded"})
        assert request.url.params.get_list("status") == ["Submitted", "Unknown"]
        assert request.url.params["page"] == "2"
        return httpx.Response(200, json=snapshot)

    client = AsyncOrdersClient("http://orders", transport=httpx.MockTransport(handle))
    try:
        assert await client.list_orders({"status": ["Submitted", "Unknown"], "page": 2}) == snapshot
        with pytest.raises(OrdersClientUnavailable, match="not ready"):
            await client.cancel_order(id=41)
    finally:
        await client.aclose()

    assert requests == [("GET", "/orders"), ("GET", "/healthz")]


@pytest.mark.asyncio
async def test_order_listing_propagates_an_unavailable_snapshot():
    def handle(request):
        assert request.url.path == "/orders"
        return httpx.Response(503, json={"detail": "orders repository unavailable"})

    client = AsyncOrdersClient("http://orders", transport=httpx.MockTransport(handle))
    try:
        with pytest.raises(OrdersClientResponseError) as failure:
            await client.list_orders({})
    finally:
        await client.aclose()

    assert failure.value.status_code == 503
    assert failure.value.detail == "orders repository unavailable"
