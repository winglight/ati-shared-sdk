import httpx
import pytest
from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from ati_shared_sdk.common.orders_api import OrderServiceClient


@pytest.mark.asyncio
async def test_matched_reporting_is_explicit_and_ledger_read_skips_health_and_retries():
    calls = []
    async def handler(request):
        calls.append(request)
        assert request.url.path == '/orders/performance/v2/ledger'
        return httpx.Response(200, json=PerformanceLedger([]).to_read_model())
    client = OrderServiceClient('http://orders', transport=httpx.MockTransport(handler))
    try:
        await client.get_performance_ledger()
        await client.get_performance_ledger(matched_reporting=True)
        assert len(calls) == 2
        assert not calls[0].url.query
        assert calls[1].url.params['matched_reporting'] == 'true'
    finally:
        await client.aclose()
