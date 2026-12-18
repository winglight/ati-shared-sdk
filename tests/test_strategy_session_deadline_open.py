"""Explicit source session liquidation price: opt-in, Risk-independent, causal."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.historical_runtime import session_policy
from ati_shared_sdk.common.session_risk import SessionPolicyError
from ati_shared_sdk.common.strategy_execution import StrategySessionClose

BASE = dict(schemaVersion='strategy-session-close.v1', noEntryBeforeCloseMinutes=5., forceCloseBeforeCloseMinutes=5.)


def config(day='2025-07-03', close='13:00:00', policy='deadline_bar_open'):
    zone=ZoneInfo('America/New_York')
    def stamp(time):
        return datetime.fromisoformat(day+'T'+time).replace(tzinfo=zone).astimezone(UTC)
    closed=stamp(close)
    execution=HistoricalExecutionConfig(strategySessionClose={**BASE, 'liquidationPricePolicy':policy},
        noOvernightSessionWindows=[{'symbol':'QQQ', 'startTime':stamp('00:00:00').isoformat(),
            'sessionOpen':stamp('09:30:00').isoformat(), 'sessionClose':closed.isoformat()}])
    session_policy.configure(execution,{'enabled':False,'rules':[{'type':'no_overnight_positions',
        'params':{'noEntryBeforeCloseMinutes':30.,'forceCloseBeforeCloseMinutes':15.}}]}, default_symbol='QQQ')
    return execution,closed


def test_absent_none_and_old_serialization_are_identical():
    old=StrategySessionClose(**BASE)
    explicit_none=StrategySessionClose(**BASE,liquidationPricePolicy=None)
    assert old.model_dump()==explicit_none.model_dump()==BASE
    assert old.model_dump_json()==explicit_none.model_dump_json()
    assert 'liquidationPricePolicy' not in HistoricalExecutionConfig(strategySessionClose=BASE).model_dump()['strategySessionClose']
    assert 'strategySessionClose' not in HistoricalExecutionConfig().model_dump()
    assert StrategySessionClose(**BASE,liquidationPricePolicy='deadline_bar_open').model_dump()['liquidationPricePolicy']=='deadline_bar_open'


@pytest.mark.parametrize('value',['bar_close','next_observed_open','',True,1,{}])
def test_unsupported_policy_values_fail_closed(value):
    with pytest.raises(ValidationError):
        StrategySessionClose(**BASE,liquidationPricePolicy=value)


@pytest.mark.parametrize('day,close', [('2025-03-07','16:00:00'),('2025-03-10','16:00:00'),
    ('2025-10-31','16:00:00'),('2025-11-03','16:00:00'),('2025-07-03','13:00:00')])
def test_normal_early_and_dst_exact_entry_exit_with_risk_off(day,close):
    execution,closed=config(day,close)
    entered,cutoff=closed-timedelta(minutes=10),closed-timedelta(minutes=5)
    assert execution.researchObservedBarPolicy is None
    assert execution._no_overnight_params is None
    assert session_policy.entry_time(execution,entered,'5m')==entered
    assert session_policy.entry_time(execution,entered-timedelta(minutes=5),'5m',at_close=True)==entered
    assert session_policy.entry_time(execution,cutoff,'5m') is None
    assert not session_policy.pending_entry_allowed(execution,entered,cutoff,'5m')
    previous={'timestamp':entered,'open':100.,'close':111.}
    target={'timestamp':cutoff,'open':222.,'close':999.}
    assert session_policy.liquidation(execution,previous,'5m',entered) is None
    result=session_policy.liquidation(execution,target,'5m',entered)
    assert result['timestamp']==cutoff and result['price']==222. and result['priceSource']=='open'
    assert result['ruleId']=='strategy.session_close'
    legacy,_=config(day,close,None)
    result=session_policy.liquidation(legacy,previous,'5m',entered)
    assert result['timestamp']==cutoff and result['price']==111. and result['priceSource']=='close'
    # Ten is not an equivalent inclusive 15:50/12:50 entry policy.
    execution.strategySessionClose.noEntryBeforeCloseMinutes=10.
    assert session_policy.entry_time(execution,entered,'5m') is None


def test_missing_deadline_or_open_cannot_backdate_or_use_later_price():
    execution,closed=config()
    entered,cutoff=closed-timedelta(minutes=10),closed-timedelta(minutes=5)
    next_open=(closed+timedelta(days=1)).replace(hour=13,minute=30)
    execution.noOvernightSessionWindows.append({'symbol':'QQQ','sessionOpen':next_open.isoformat(),
        'sessionClose':(next_open+timedelta(hours=6,minutes=30)).isoformat()})
    for late in (closed,next_open):
        with pytest.raises(SessionPolicyError,match='no bar was available'):
            session_policy.liquidation(execution,{'timestamp':late,'open':333.,'close':444.},'5m',entered)
    with pytest.raises(SessionPolicyError,match='observable valid price'):
        session_policy.liquidation(execution,{'timestamp':cutoff,'close':999.},'5m',entered)
    with pytest.raises(SessionPolicyError,match='no observable session-cutoff liquidation'):
        session_policy.assert_complete(execution,entered,'5m',closed)


def test_strategy_price_opt_in_does_not_change_independent_risk_price_policy():
    execution,closed=config()
    session_policy.configure(execution,{'rules':[{'type':'no_overnight_positions',
        'params':{'noEntryBeforeCloseMinutes':10.,'forceCloseBeforeCloseMinutes':10.}}]},default_symbol='QQQ')
    entered=closed-timedelta(minutes=30)
    result=session_policy.liquidation(execution,{'timestamp':closed-timedelta(minutes=15),
        'open':100.,'close':123.},'5m',entered)
    assert result['ruleId']=='no_overnight_positions' and result['priceSource']=='close' and result['price']==123.


@pytest.mark.parametrize('split',[False,True])
@pytest.mark.parametrize('price_policy,exit_price',[('deadline_bar_open',222.),('deadline_bar_close',111.)])
def test_native_economic_loop_preserves_qty_cost_and_deadline_price(monkeypatch,split,price_policy,exit_price):
    from ati_shared_sdk.common.historical_runtime import prepared,replay,economics
    from test_prepared_historical_replay import fixture,run
    args=fixture('reverse')
    args['execution'].update(defaultQuantity=7)
    # Reuse the existing reverse-signal EE fixture without extra exit rules.
    # Session execution remains independent of the Risk evaluator.
    entry_start=datetime.fromisoformat(args['bars'][-3]['timestamp'])
    entry=entry_start+timedelta(minutes=5)
    deadline=entry+timedelta(minutes=5)
    args['bars'][-2].update(open=100.,close=111.,high=112.,low=99.)
    args['bars'][-1].update(open=222.,close=999.,high=1000.,low=221.)
    use_policy=True
    def signals(self,workflow,bars,request,market,**kwargs):
        result=[]
        for bar in bars:
            action = 'BUY' if bar['timestamp']==entry_start else ('EXIT_LONG' if not use_policy and bar['timestamp']==entry else None)
            result.append(None if action is None else dict(action=action,intent='OPEN' if action=='BUY' else 'CLOSE',symbol='QQQ',quantity=7,
                timestamp=bar['timestamp'],metadata={'nextBarOpenContract':'exact_next_open.v1',
                    'expectedNextBarOpenEpoch':(entry if action=='BUY' else deadline).timestamp()}))
        return result
    monkeypatch.setattr(prepared._PreparedOwner,'_try_compute_fast_signals',signals)
    def forbidden(*args,**kwargs):
        raise AssertionError('Risk evaluator must not run')
    monkeypatch.setattr(economics,'evaluate_runtime_risk_rule',forbidden)
    async def capture(owner,run_id,workflow,market,ee,**kwargs):
        execution=owner.request.execution
        execution.strategySessionClose=StrategySessionClose(**BASE,liquidationPricePolicy=price_policy) if use_policy else None
        execution.noOvernightSessionWindows=[{'symbol':'QQQ','sessionOpen':args['session']['sessionOpen'],
            'sessionClose':args['session']['sessionClose']}]
        owner._effective_risk_spec=lambda workflow,request:{'enabled':False,'rules':{}}
        if split:
            a=SimpleNamespace(**vars(market));a.primary_bars=market.primary_bars[:-1]
            state=await replay.replay_history_batch(owner,run_id,workflow,a,ee,**{**kwargs,'final_chunk':False})
            b=SimpleNamespace(**vars(market));b.primary_bars=market.primary_bars[-1:]
            return await replay.replay_history_batch(owner,run_id,workflow,b,ee,state,**kwargs)
        return await replay.replay_history_batch(owner,run_id,workflow,market,ee,**kwargs)
    monkeypatch.setattr(prepared,'replay_history_batch',capture)
    result=run(args)
    assert result['positionFlat'] and result['roundCount']==1
    trade=result['trades'][0]
    assert trade['quantity']==7 and datetime.fromisoformat(trade['entryTime'])==entry and datetime.fromisoformat(trade['exitTime'])==deadline
    assert trade['entryPrice']==100. and trade['exitPrice']==exit_price
    assert trade['commission']>0
    assert not result['accountRiskTransitions']
    if price_policy == 'deadline_bar_close':
        assert trade['riskTrigger']['priceSource'] == 'close'
        return
    use_policy=False
    reference=run(args)
    assert reference['positionFlat'] and reference['roundCount']==1
    expected=reference['trades'][0]
    for field in ('quantity','entryTime','exitTime','entryPrice','exitPrice','commission','grossPnl'):
        assert trade[field]==expected[field], field
