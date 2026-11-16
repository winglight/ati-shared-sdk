"""Catalog annotations never replace reading the actual requested window."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.market_data.registered_read_tail import instant,registered_empty_tail_plan


def source(symbol='MNQ',asset='future',end='2026-10-06T00:00:00Z',timeframe='5m'):
    return {'symbol':symbol,'assetClass':asset,'instrumentId':asset+'.'+symbol,'timeframe':timeframe,
        'sourceVersionId':'import-sha256-'+symbol,'datasetId':f'bars:{asset}.{symbol}:{timeframe}:raw',
        'start':'2019-05-05T22:00:00Z','endExclusive':end,
        'attributes':{'timestampConvention':'bar_start','timezone':'UTC',
                      'calendar':'CME_FUTURES' if asset=='future' else 'US_EQUITIES'}}


def request(rows,start='2025-09-01T00:00:00Z',end='2025-10-01T00:00:00Z'):
    return SimpleNamespace(start_time=instant(start),end_time=instant(end),
        worker_context={'__cloudStudyOperationId__':'original-operation'},
        execution=SimpleNamespace(marketSession='RTH',flatten_at_end=True),
        market_data_source_bindings={row['symbol']+'|'+row['timeframe']:
            {k:row[k] for k in ('sourceVersionId','datasetId')} for row in rows})


class Catalog:
    def __init__(self,rows):self.rows=rows;self.calls=[]
    async def source_bindings_catalog(self,**kwargs):
        self.calls.append(kwargs['symbol'])
        return {'items':[row for row in self.rows if row['symbol']==kwargs['symbol']], 'nextCursor':None}


@pytest.mark.asyncio
async def test_in_bounds_original_futures_month_needs_no_empty_tail_proof():
    row=source();r=request([row])
    assert await registered_empty_tail_plan(Catalog([row]),r,[('MNQ','5m')],{},{},
        r.market_data_source_bindings)=={}


@pytest.mark.asyncio
async def test_mixed_sources_preserve_physical_query_instead_of_catalog_clipping():
    rows=[source(),source('MES',end='2025-09-30T23:00:00Z')];r=request(rows);catalog=Catalog(rows)
    assert await registered_empty_tail_plan(catalog,r,[('MNQ','5m'),('MES','5m')],{},{},r.market_data_source_bindings)=={}
    assert catalog.calls==[]


@pytest.mark.asyncio
@pytest.mark.parametrize('asset',['stock','etf'])
async def test_mixed_future_with_equity_does_not_infer_empty_physical_tail(asset):
    rows=[source(),source('SPY',asset=asset,end='2022-12-30T21:00:00Z',timeframe='1m')]
    r=request(rows,start='2022-12-01T05:00:00Z',end='2023-01-01T05:00:00Z')
    result=await registered_empty_tail_plan(Catalog(rows),r,[('MNQ','5m'),('SPY','1m')],{},{},r.market_data_source_bindings)
    assert result=={}
    assert r.end_time==instant('2023-01-01T05:00:00Z')


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation',[
    {'instrumentId':'future.MES'}, {'timeframe':'1m'}, {'assetClass':'etf'},
    {'sourceVersionId':'same-window-other-source'}, {'datasetId':'bars:future.MES:5m:raw'},
])
async def test_catalog_identity_does_not_gate_the_physical_read(mutation):
    row=source();r=request([row]);changed={**deepcopy(row),**mutation}
    catalog=Catalog([changed])
    assert await registered_empty_tail_plan(catalog,r,[('MNQ','5m')],{},{},r.market_data_source_bindings)=={}
    assert catalog.calls==[]

