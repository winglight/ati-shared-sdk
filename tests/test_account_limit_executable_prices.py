"""Continuous account limits are triggers, never observed fill quotes."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.prop_evaluation import historical_account_limit_fill, historical_account_limit_fill_price
from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin
from ati_shared_sdk.common.historical_runtime.models import StudioBacktestExecutionConfig
from ati_shared_sdk.common.historical_runtime.state import _OpenPosition


def fill(*, side='LONG', entry=100, trigger=99.88, open_=100, low=99, high=101, symbol='MES', **overrides):
    direction=1 if side=='LONG' else -1
    args=dict(cash=100000.,entry_price=entry,side=side,quantity=4.,point_value=5.,
        trigger_equity=100000.+(trigger-entry)*20*direction,
        bar={'open':open_,'low':low,'high':high,'close':open_},symbol=symbol)
    args.update(overrides)
    return historical_account_limit_fill(**args)


@pytest.mark.parametrize('side,entry,trigger,expected',[
    ('LONG',4485.75,4481.736000000003,4481.5),
    ('SHORT',4509.5,4519.259999999998,4519.5),
    ('LONG',4388.5,4378.490000000002,4378.25),
])
def test_three_persisted_incident_thresholds_are_not_used_as_fills(side,entry,trigger,expected):
    result=fill(side=side,entry=entry,trigger=trigger,open_=entry,low=min(trigger,entry)-1,high=max(trigger,entry)+1)
    assert result.price==result.order_price==expected
    assert result.theoretical_price==pytest.approx(trigger,abs=1e-10)
    assert Decimal(str(result.price))%Decimal('.25')==0
    assert result.price_increment==.25


@pytest.mark.parametrize('side,trigger,open_,expected',[
    ('LONG',99.88,99.,99.),('SHORT',100.12,101.,101.),
    ('LONG',99.88,100.,99.75),('SHORT',100.12,100.,100.25),
    ('LONG',99.75,100.,99.75),('SHORT',100.25,100.,100.25),
])
def test_gap_and_exact_grid_preserve_adverse_stop_convention(side,trigger,open_,expected):
    result=fill(side=side,trigger=trigger,open_=open_,low=98,high=102)
    assert result.price==expected


@pytest.mark.parametrize('side,trigger,low,high',[
    ('LONG',99.88,99.8,101.),('SHORT',100.12,99.,100.2),
    ('LONG',99.88,99.81,99.89),('SHORT',100.12,100.11,100.19),
])
def test_theoretical_cross_without_reachable_executable_tick_is_rejected(side,trigger,low,high):
    with pytest.raises(ValueError,match='reachable executable tick'):
        fill(side=side,trigger=trigger,open_=100,low=low,high=high)


@pytest.mark.parametrize('symbol,trigger,expected,tick',[
    ('MES',99.88,99.75,'.25'),('FUT:MNQZ6',99.88,99.75,'.25'),
    ('RTY',99.88,99.8,'.1'),('MYM',99.88,99.,'1'),('QQQ',99.888,99.88,'.01'),
])
def test_instrument_increment_not_slippage_cost_tick(symbol,trigger,expected,tick):
    result=fill(symbol=symbol,trigger=trigger)
    assert result.price==expected
    assert Decimal(str(result.price))%Decimal(tick)==0


@pytest.mark.parametrize('kwargs',[{'quantity':0},{'point_value':-1},{'quantity':True},
    {'cash':float('nan')},{'trigger_equity':float('inf')},{'symbol':''},
    {'side':'UNKNOWN'},{'symbol':'FUT:UNKNOWN'}])
def test_invalid_exposure_or_instrument_fails_closed(kwargs):
    with pytest.raises(ValueError):fill(**kwargs)


def test_price_only_entry_point_still_requires_instrument_and_returns_same_legal_price():
    args=dict(cash=100000.,entry_price=100.,side='LONG',quantity=4.,point_value=5.,trigger_equity=99997.6,
              bar={'open':100,'high':101,'low':99},symbol='MES')
    assert historical_account_limit_fill_price(**args)==historical_account_limit_fill(**args).price==99.75
    del args['symbol']
    with pytest.raises(TypeError):historical_account_limit_fill_price(**args)


@pytest.mark.parametrize('ticks,expected',[(0,99.75),(1,99.5),(.5,99.5)])
def test_real_economic_close_accounts_for_fee_and_slippage_once_and_keeps_trigger_evidence(ticks,expected):
    timestamp=datetime(2022,2,1,15,tzinfo=UTC)
    execution=StudioBacktestExecutionConfig(initialCash=100000.,commissionPerContract=2.12,
        slippageModel={'type':'fixed_ticks','ticks':ticks,'tickSize':.25})
    state=SimpleNamespace(request=SimpleNamespace(execution=execution,symbols=['MES'],timeframe='1m',unified_runtime_shadow=None),trades=[],markers=[])
    position=_OpenPosition(symbol='MES',side='LONG',quantity=4.,entry_time=timestamp,entry_price=100.)
    result=fill()
    closed,cash=HistoricalEconomicsMixin()._close_position(state=state,position=position,
        bar={'timestamp':timestamp+timedelta(minutes=1),'open':100,'high':101,'low':99,'close':100},
        price=result.price,protection_fill=result,cash=100000.,point_value=5.,
        reason='flatten_and_lock_session',ee_rule_id='optional.daily_loss_limit')
    trade=state.trades[0].model_dump(by_alias=True)
    assert closed is None and trade["exitPrice"]==expected
    assert trade["grossPnl"]==(expected-100)*4*5
    assert trade["commission"]==pytest.approx(16.96)
    assert cash==100000.+trade["pnl"]
    assert trade["pnl"]==trade["grossPnl"]-trade["commission"]
    evidence=trade["slippageEvidence"]
    assert evidence['exitRawPrice']==99.75 and evidence['exitPriceImpact']==99.75-expected
    assert evidence['theoreticalTriggerPrice']==pytest.approx(99.88)
    assert evidence['executableOrderPrice']==99.75 and evidence['priceIncrement']==.25
