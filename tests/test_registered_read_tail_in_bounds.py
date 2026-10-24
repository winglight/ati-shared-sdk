"""Exact in-bounds sources do not need an equity-only civil-tail proof."""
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
async def test_mixed_sources_check_the_out_of_bounds_future_instead_of_globally_skipping():
    rows=[source(),source('MES',end='2025-09-30T23:00:00Z')];r=request(rows);catalog=Catalog(rows)
    with pytest.raises(ValueError,match='source_identity_mismatch'):
        await registered_empty_tail_plan(catalog,r,[('MNQ','5m'),('MES','5m')],{},{},r.market_data_source_bindings)
    assert catalog.calls==['MNQ','MES']


@pytest.mark.asyncio
@pytest.mark.parametrize('asset',['stock','etf'])
async def test_mixed_future_with_equity_preserves_original_equity_civil_tail_proof(asset):
    rows=[source(),source('SPY',asset=asset,end='2022-12-30T21:00:00Z',timeframe='1m')]
    r=request(rows,start='2022-12-01T05:00:00Z',end='2023-01-01T05:00:00Z')
    result=await registered_empty_tail_plan(Catalog(rows),r,[('MNQ','5m'),('SPY','1m')],{},{},r.market_data_source_bindings)
    assert set(result)=={('SPY','1m')}
    assert result[('SPY','1m')].read_end_exclusive=='2022-12-30T21:00:00+00:00'
    assert len(result[('SPY','1m')].expected_session_dates)==21


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation',[
    {'instrumentId':'future.MES'}, {'timeframe':'1m'}, {'assetClass':'etf'},
    {'sourceVersionId':'same-window-other-source'}, {'datasetId':'bars:future.MES:5m:raw'},
])
async def test_in_bounds_window_does_not_bypass_exact_identity(mutation):
    row=source();r=request([row]);changed={**deepcopy(row),**mutation}
    with pytest.raises(ValueError,match='source_identity'):
        await registered_empty_tail_plan(Catalog([changed]),r,[('MNQ','5m')],{},{},r.market_data_source_bindings)
