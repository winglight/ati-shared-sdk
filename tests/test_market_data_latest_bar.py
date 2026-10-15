import asyncio

import httpx
import pytest

from ati_shared_sdk.common.market_data import api


@pytest.mark.asyncio
@pytest.mark.parametrize("force_refresh", [False, True])
async def test_latest_bar_explicitly_forwards_refresh_choice(force_refresh):
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"symbol": "SOXS", "close": 46.54})

    client = api.MarketDataServiceClient(
        "http://market", transport=httpx.MockTransport(respond)
    )
    try:
        result = await client.fetch_latest_bar(
            "SOXS", timeframe="bar_1d", force_refresh=force_refresh
        )
        assert result.close == 46.54
        assert requests[0].url.params["force_refresh"] == str(force_refresh).lower()
        assert requests[0].url.params["timeframe"] == "bar_1d"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_latest_bar_total_deadline_cancels_pending_request(monkeypatch):
    monkeypatch.setattr(api, "_LATEST_BAR_REQUEST_TIMEOUT_SECONDS", 0.02)
    cancelled = asyncio.Event()

    async def respond(request):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = api.MarketDataServiceClient(
        "http://market", transport=httpx.MockTransport(respond)
    )
    try:
        with pytest.raises(
            api.MarketDataServiceUnavailable, match="Latest bar request timed out"
        ):
            await asyncio.wait_for(client.fetch_latest_bar("SOXS"), timeout=1)
        assert cancelled.is_set()
    finally:
        await client.aclose()
