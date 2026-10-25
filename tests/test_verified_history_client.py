from datetime import datetime,timedelta,timezone
import httpx
import pytest
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient

@pytest.mark.asyncio
async def test_verified_history_has_its_own_timeout_without_mutating_shared_client():
    observed=[]
    async def handler(request):
        observed.append((request.url.path,request.extensions['timeout']['read']))
        return httpx.Response(200,json={'symbol':'ABC','timeframe':'bar_5m','count':0,'items':[], 'sourceCoverage':{'complete':True}})
    client=MarketDataServiceClient(base_url='http://market.test',transport=httpx.MockTransport(handler))
    start=datetime(2026,10,20,13,30,tzinfo=timezone.utc)
    try:
        result=await client.fetch_verified_historical(symbol='ABC',timeframe='5m',start=start,end=start+timedelta(hours=1))
        assert result.source_coverage=={'complete':True}
        await client.fetch_historical(symbol='ABC',timeframe='5m',start=start,end=start+timedelta(hours=1),schedule_backfill=False)
        assert observed==[('/market/historical/verified',90.0),('/market/historical',20.0)]
    finally:await client.aclose()
