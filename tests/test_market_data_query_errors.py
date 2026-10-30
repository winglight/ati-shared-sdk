"""Structured HTTP rejection is distinct from an unknown transport outcome."""
import httpx
import pytest

from ati_shared_sdk.common.market_data import query_client as module


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[400,403,409,503])
async def test_query_rejection_preserves_actual_http_status(monkeypatch,status):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request:httpx.Response(status,json={'detail':'fixture owner rejection'}))) as http:
        monkeypatch.setattr(module,'shared_async_client',lambda factory:http)
        client=module.StudioMarketDataQueryClient('https://fixture.invalid',service_secret='fixture-only')
        with pytest.raises(module.StudioMarketDataQueryError) as error:
            await client._request('POST','/internal/historical-bar-evidence/register',json={})
    assert error.value.http_status==status
    assert error.value.diagnostic_code=='HTTP_REJECTED'


@pytest.mark.asyncio
async def test_query_transport_failure_has_no_invented_rejection_status(monkeypatch):
    def unavailable(request):raise httpx.ReadTimeout('fixture response lost',request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as http:
        monkeypatch.setattr(module,'shared_async_client',lambda factory:http)
        client=module.StudioMarketDataQueryClient('https://fixture.invalid',service_secret='fixture-only')
        with pytest.raises(module.StudioMarketDataQueryError) as error:
            await client._request('POST','/internal/historical-bar-evidence/register',json={})
    assert error.value.http_status is None
    assert error.value.diagnostic_code=='REQUEST_TIMEOUT'
