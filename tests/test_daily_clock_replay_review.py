"""Independent review: real strict closure binding and durable continuation."""
import asyncio
import importlib.util
import pickle
from pathlib import Path
import pytest
from ati_shared_sdk.common.next_open_schedule import StrategyNextOpenSchedule
from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
from ati_shared_sdk.common.historical_runtime.state import _ReplaySession

_spec=importlib.util.spec_from_file_location('_daily_review_fixture',Path(__file__).with_name('test_daily_clock_replay.py'))
_fixture=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(_fixture)
harness,dt=_fixture.harness,_fixture.dt


def schedule(end='2025-10-12T22:00:00Z'):
    return StrategyNextOpenSchedule.model_validate(dict(schemaVersion='strategy-next-open-schedule.v1',scheduleId='frozen-review-only',startTime='2025-10-09T00:00:00Z',endTime='2025-10-17T00:00:00Z',symbols=['MNQ'],closures=[dict(symbol='MNQ',startTime='2025-10-10T21:00:00Z',endTime=end,evidenceRef='fixture:explicit-weekend')]))


def test_calendar_daily_ledger_with_original_strict_weekend_schedule():
    owner,req,w,market,ee,policies=harness();req.execution.strategyNextOpenSchedule=schedule()
    asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
    assert owner.state.trades[0].entry_time==dt('2025-10-12T22:00:00Z')
    assert owner.state.trades[0].exit_time==dt('2025-10-13T22:00:00Z')
    assert owner.state.trades[0].pnl==19.


def test_conflicting_frozen_closure_still_rejects_not_next_available():
    owner,req,w,market,ee,policies=harness();req.execution.strategyNextOpenSchedule=schedule('2025-10-12T22:01:00Z')
    with pytest.raises(ValueError,match='inside scheduled closure'):
        asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
    assert not owner.state.trades


def test_actual_pickle_continuation_preserves_ledger():
    one,_,w,m,ee,p=harness()
    asyncio.run(replay_history_batch(one,'fixture',w,m,ee,policies=p))
    split,_,w,m,ee,p=harness();bars=m.primary_bars
    async def run():
        m.primary_bars=bars[:1]
        session=await replay_history_batch(split,'fixture',w,m,ee,policies=p,final_chunk=False,total_bars=3)
        restored=pickle.loads(pickle.dumps(session))
        assert restored.daily_clock_previous==session.daily_clock_previous
        m.primary_bars=bars[1:]
        await replay_history_batch(split,'fixture',w,m,ee,policies=p,session=restored,total_bars=3)
    asyncio.run(run())
    assert [(t.entry_time,t.exit_time,t.entry_price,t.exit_price,t.pnl) for t in one.state.trades]==[(t.entry_time,t.exit_time,t.entry_price,t.exit_price,t.pnl) for t in split.state.trades]


def test_legacy_checkpoint_missing_daily_state_restores_without_upgrade():
    session=_ReplaySession(cash=100.,point_value=2.,equity_peak=100.)
    checkpoint=session.__getstate__();del checkpoint['state']['daily_clock_previous']
    restored=_ReplaySession.__new__(_ReplaySession);restored.__setstate__(checkpoint)
    assert restored.daily_clock_previous is None and restored.cash==100.


def test_daily_continuation_without_previous_proof_fails_closed():
    owner,_,w,m,ee,p=harness();bars=m.primary_bars
    async def run():
        m.primary_bars=bars[:1]
        session=await replay_history_batch(owner,'fixture',w,m,ee,policies=p,final_chunk=False,total_bars=3)
        session.daily_clock_previous=None
        m.primary_bars=bars[1:]
        with pytest.raises(ValueError,match='daily_clock_continuation_evidence_missing'):
            await replay_history_batch(owner,'fixture',w,m,ee,policies=p,session=session,total_bars=3)
    asyncio.run(run())


def native_risk_rule(kind, params=None):
    from ati_shared_sdk.common.risk_ee_spec import get_strategy_risk_rule_registry
    contract=get_strategy_risk_rule_registry()[kind]
    return dict(ruleId='review-'+kind,ruleType=kind,enabled=True,subjectScope=contract['subjectScope'],phase=contract['phase'],action='block',hardConstraint=True,params=params if params is not None else contract['params'])


@pytest.mark.parametrize('quantity,expected_fills',[(1,True),(2,False)])
def test_real_native_risk_on_order_quantity_admission_ledger(quantity,expected_fills):
    owner,req,w,market,ee,policies=harness()
    req.execution.default_quantity=quantity
    w.runtime_specs.risk_spec={'schemaVersion':'strategy-risk-overlay.v3','rules':[native_risk_rule('max_order_quantity',{'maxQuantity':1})]}
    effective=owner._effective_risk_spec(w,req)
    assert effective['enabled'] is True
    assert effective['rules']['order'][0]['type']=='max_order_quantity'
    observed=[]; original=owner._entry_risk_allows
    def capture(*args,**kwargs):
        result=original(*args,**kwargs);observed.append(result);return result
    owner._entry_risk_allows=capture
    asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
    assert observed and bool(owner.state.trades)==expected_fills
    if expected_fills:
        assert all(observed)
        trade=owner.state.trades[0]
        assert trade.quantity==1 and trade.pnl==19.
        assert trade.entry_time==dt('2025-10-12T22:00:00Z')
    else:
        assert not any(observed)


def test_real_native_no_overnight_rule_rejected_before_fill():
    owner,req,w,market,ee,policies=harness()
    w.runtime_specs.risk_spec={'schemaVersion':'strategy-risk-overlay.v3','rules':[native_risk_rule('no_overnight_positions')]}
    assert owner._effective_risk_spec(w,req)['rules']['position'][0]['type']=='no_overnight_positions'
    with pytest.raises(ValueError,match='daily_clock_unsupported_intraday_no_overnight_positions'):
        asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
    assert not owner.state.trades


@pytest.mark.parametrize('params,supported',[
    ({'maxHoldingBars':2},True),
    ({'maxHoldingSeconds':60},False),
    ({'maxHoldingBars':2,'maxHoldingSeconds':60},False),
])
def test_real_compiled_native_time_stop_capability(params,supported):
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    owner,req,w,market,ee,policies=harness()
    w.runtime_specs.ee_spec['rules'].append(dict(ruleId='review-time',layer='risk',semantic='time_stop.max_holding',enabled=True,triggerParams=params))
    ee=compile_strategy_v3_exit(w.runtime_specs.ee_spec,timeframe='1d')
    assert ee.strategy_ee_spec.layers.risk[0].type=='timeStop'
    if supported:
        asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
        assert owner.state.trades and owner.state.trades[0].pnl==19.
    else:
        with pytest.raises(ValueError,match='daily_clock_unsupported_intraday_ee_deadline'):
            asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
        assert not owner.state.trades
