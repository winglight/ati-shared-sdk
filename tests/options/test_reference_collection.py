"""Provider fixtures are synthetic; no network or production cache is used."""
import asyncio
from datetime import datetime, timezone
from copy import deepcopy
import httpx
import pytest

from ati_shared_sdk.broker_adapters.alpaca.reference_collection import ResearchReferenceCollector, SOURCES
from ati_shared_sdk.common.options.reference_inputs import OptionReferenceInput
from ati_shared_sdk.common.options.errors import OptionDomainError

NOW = datetime(2026,10,14,14,tzinfo=timezone.utc)


class Cache:
    def __init__(self): self.values = {}; self.ttls = {}
    def get(self, key): return self.values.get(key)
    def set(self, key, value, **kw): self.values[key] = value; self.ttls[key] = kw['ex']


def collector(cache=None, namespace='local:options:reference-source', rate=3.87, actions=None):
    calls = []
    def handle(req):
        calls.append(req)
        if req.url.host == 'markets.newyorkfed.org':
            assert 'APCA-API-SECRET-KEY' not in req.headers
            body = {'refRates':[{'type':'SOFR','effectiveDate':'2026-10-13','percentRate':rate}]}
        elif req.url.path == '/v2/calendar':
            body = [dict(date=f'2026-10-{day}',open='09:30',close='16:00' if day != 16 else '13:00') for day in (14,15,16)]
        else:
            assert req.headers['APCA-API-KEY-ID'] == 'test-environment-key'
            assert req.url.params['start'] == '2025-10-13'
            body = actions if actions is not None else {'corporate_actions':{'cash_dividends':[]}}
        return httpx.Response(200, json=body)
    service = ResearchReferenceCollector(cache or Cache(), namespace=namespace,
        headers={'APCA-API-KEY-ID':'test-environment-key','APCA-API-SECRET-KEY':'test-secret'},
        trading_base='https://paper-api.alpaca.markets/v2', connection_revision='test-credentials-revision',
        client_factory=lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(handle), **kw), clock=lambda:NOW)
    return service, calls


@pytest.mark.asyncio
async def test_cache_reuse_coalesces_reads_and_isolates_environments_and_accounts():
    cache = Cache(); local,calls = collector(cache)
    args=('connection','account','SPY','2026-10-18')
    a,b = await asyncio.gather(local.collect(*args),local.collect(*args))
    assert a == b and len(calls) == 3
    assert {86400,604800,2592000} <= set(cache.ttls.values())
    assert a['provenance']['environment'] == 'local'
    assert a['provenance']['calibrated_zero_curve'] is False
    cloud, cloud_calls = collector(cache, 'cloud:studio-md:reference-source')
    await cloud.collect(*args)
    assert len(cloud_calls) == 3  # Cannot consume Local receipts in the same Redis.
    await local.collect('connection','different-account','SPY','2026-10-18')
    assert len(calls) == 6
    # Source TTL expiration/revision cannot retain an old normalized rate.
    for key in list(cache.values):
        if ':raw:' not in key: del cache.values[key]
    refreshed, _ = collector(cache, rate='4.00')
    changed = await refreshed.collect(*args)
    assert changed['documents'][0]['source_revision'] != a['documents'][0]['source_revision']


@pytest.mark.asyncio
async def test_calendar_and_announced_dividend_provenance():
    service,_=collector(actions={'corporate_actions':{'cash_dividends':[
        {'symbol':'SPY','ex_date':'2026-10-16','rate':'1.25','currency':'USD'},
        {'symbol':'SPY','ex_date':'2026-09-18','rate':'1.2','currency':'USD'}]}})
    result=await service.collect('connection','account','SPY','2026-10-18')
    docs={d['dataset_kind']:d for d in result['documents']}
    dividends=docs['DIVIDENDS']['dividends']
    assert len(dividends)==1 and dividends[0]['announced_at']=='2026-10-14T14:00:00Z'
    sessions={s['trade_date']:s for s in docs['TRADING_CALENDAR']['sessions']}
    assert sessions['2026-10-14']['option_last_trade_at']=='2026-10-14T20:15:00Z'
    assert sessions['2026-10-16']['option_last_trade_at']=='2026-10-16T17:00:00Z'
    assert sessions['2026-10-18']['closed'] is True
    assert docs['DIVIDENDS']['research_assumptions']==['CURRENTLY_ANNOUNCED_CASH_DIVIDENDS']
    legacy=deepcopy(docs['DIVIDENDS']);legacy.pop('research_assumptions')
    assert OptionReferenceInput.model_validate(legacy).model_dump(mode='json',by_alias=True)==legacy


@pytest.mark.asyncio
async def test_partial_or_cyclic_provider_responses_do_not_become_empty_dividends():
    service,_=collector(actions={})
    with pytest.raises(OptionDomainError,match='DIVIDEND_COVERAGE_UNKNOWN'):
        await service.collect('connection','account','SPY','2026-10-18')
    service,_=collector(actions={'corporate_actions':{'cash_dividends':[]},'next_page_token':'cycle'})
    with pytest.raises(OptionDomainError,match='REFERENCE_PAGINATION_INVALID'):
        await service.collect('connection','account','SPY','2026-10-18')


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol',['AAPL','XLF','BRK.B'])
async def test_native_stock_and_etf_references_have_no_symbol_whitelist_or_inferred_late_close(symbol):
    service,calls=collector()
    result=await service.collect('connection','account',symbol,'2026-10-18')
    assert len(calls)==3
    assert all(d['underlying']==symbol for d in result['documents'])
    sessions=next(d for d in result['documents'] if d['dataset_kind']=='TRADING_CALENDAR')['sessions']
    assert sessions[0]['option_last_trade_at']=='2026-10-14T20:00:00Z'
    assert result['provenance']['collector_version']=='research-reference/v2'


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,through',[('AAPL','2026-10-13'),('XLF','2027-10-15'),('../SPY','2026-10-18')])
async def test_reference_scope_still_rejects_invalid_symbols_or_unbounded_dates(symbol,through):
    service,calls=collector()
    with pytest.raises(OptionDomainError,match='REFERENCE_RANGE_INVALID'):
        await service.collect('connection','account',symbol,through)
    assert calls==[]
