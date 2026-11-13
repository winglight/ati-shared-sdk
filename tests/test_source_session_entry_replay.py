"""Synthetic bars through the existing native replay, not a replacement engine."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import json
import pickle
import pytest
from test_prepared_historical_replay import fixture, run
from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_matching_sessions
from ati_shared_sdk.common.source_session_entry_budget import StrategySessionEntryLimit
from ati_shared_sdk.common.historical_runtime import prepared, replay


def policy(start,end,maximum=3):
    data=cme_equity_matching_sessions('future.MNQ',start,end)
    def serial(value):
        if isinstance(value,datetime):return value.isoformat().replace('+00:00','Z')
        raise TypeError
    return StrategySessionEntryLimit.model_validate(dict(schemaVersion='strategy-session-entry-limit.v1',
        maxFilledEntriesPerSession=maximum,timezone='America/Chicago',instrumentId='future.MNQ',
        calendarProfile='CME_EQUITY_GLOBEX_ETH',calendarVersion=data['calendarVersion'],
        calendarEvidenceHash=data['evidenceHash'],sessions=json.loads(json.dumps(data['sessions'],default=serial))))


@pytest.mark.parametrize('reject_at_fill',[False,True])
@pytest.mark.parametrize('cross_midnight',[False,True])
@pytest.mark.parametrize('split',[False,True])
@pytest.mark.parametrize('daily_limit',[0,2])
def test_native_replay_counts_source_session_independent_of_account_daily(monkeypatch,split,daily_limit,cross_midnight,reject_at_fill):
    from ati_shared_sdk.common.source_session_entry_budget import SourceSessionEntryBudget
    original_capacity=SourceSessionEntryBudget.has_capacity
    if reject_at_fill:
        def capacity(self,timestamp,exclude_order_id=None):
            return False if exclude_order_id is not None else original_capacity(self,timestamp)
        monkeypatch.setattr(SourceSessionEntryBudget,'has_capacity',capacity)
    args=fixture()
    args=json.loads(json.dumps(args).replace('2026-01','2023-01'))
    expected=2 if daily_limit and not cross_midnight else 3
    if reject_at_fill: expected=0
    args['workflow']['runtimeSpecs']['riskSpec']['rules']=[]
    args['workflow']['runtimeSpecs']['eeSpec']['rules']=[
        {'ruleId':'stop','layer':'risk','semantic':'hard_stop.fixed_points','enabled':True,'triggerParams':{'mode':'fixed_points','value':1}},
        {'ruleId':'tp','layer':'profit','semantic':'take_profit.rr','enabled':True,'triggerParams':{'rr':1}}]
    for row in args['bars']+args['warmup_bars']:row.update(open=100.,high=102.,low=99.5,close=100.)
    def signals(self,workflow,bars,request,market,**kw):
        return [dict(action='BUY',intent='OPEN',symbol='MNQ',quantity=1,timestamp=b['timestamp'],
            metadata={'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':(b['timestamp']+timedelta(minutes=5)).timestamp()}) for b in bars]
    monkeypatch.setattr(prepared._PreparedOwner,'_try_compute_fast_signals',signals)
    observed=[]
    async def capture(owner,run_id,workflow,market,ee,**kw):
        # Prepared-report harness is cash-equity only. Bind the synthetic
        # native loop to MNQ explicitly; this does not test public ingress.
        if cross_midnight:
            shift=timedelta(hours=9)
            owner.request.start_time += shift
            owner.request.end_time += shift
            for row in market.primary_bars:
                row['timestamp'] += shift
        owner.request.symbols=['MNQ']
        owner._point_value=lambda symbol:2
        owner.request.execution.strategySessionEntryLimit=policy(owner.request.start_time,owner.request.end_time)
        risk={'enabled':bool(daily_limit),'rules':{'preEntry':[
            {'ruleId':'daily','type':'daily_trade_limit','enabled':True,'params':{'maxTradesPerDay':daily_limit}}] if daily_limit else []}}
        owner._effective_risk_spec=lambda *a:risk
        if split:
            left=SimpleNamespace(**vars(market));left.primary_bars=market.primary_bars[:4]
            state=await replay.replay_history_batch(owner,run_id,workflow,left,ee,**{**kw,'final_chunk':False})
            state=pickle.loads(pickle.dumps(state))
            right=SimpleNamespace(**vars(market));right.primary_bars=market.primary_bars[4:]
            state=await replay.replay_history_batch(owner,run_id,workflow,right,ee,state,**kw)
        else:state=await replay.replay_history_batch(owner,run_id,workflow,market,ee,**kw)
        observed.append(state)
        return state
    monkeypatch.setattr(prepared,'replay_history_batch',capture)
    result=run(args)
    assert result['roundCount']==expected
    assert all(t['quantity']==1 for t in result['trades'])
    assert sum(observed[0].filled_entry_budget.counts().values())==expected
    assert observed[0].filled_entry_budget.timezone_name=='UTC'
    if daily_limit and cross_midnight and not reject_at_fill:
        assert sorted(observed[0].filled_entry_budget.counts().values())==[1,2]
    assert observed[0].source_session_entry_budget is not None


def test_absent_policy_preserves_legacy_checkpoint_and_prepared_refuses_unhandled_field():
    from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
    from ati_shared_sdk.common.historical_runtime.state import _ReplaySession
    assert 'strategySessionEntryLimit' not in HistoricalExecutionConfig().model_dump(by_alias=True)
    state=_ReplaySession(cash=1,point_value=2,equity_peak=1)
    assert 'sourceSessionEntryBudget' not in state.__getstate__()
    assert pickle.loads(pickle.dumps(state)).source_session_entry_budget is None
    args=fixture();args['execution']['strategySessionEntryLimit']={'schemaVersion':'strategy-session-entry-limit.v1'}
    assert prepared.capability(args['workflow'],args['execution'])['available'] is False


def test_session_policy_refuses_close_fill():
    from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
    p=policy(datetime(2023,1,5,tzinfo=UTC),datetime(2023,1,6,tzinfo=UTC))
    with pytest.raises(ValueError,match='single-position next_bar_open'):
        HistoricalExecutionConfig(strategySessionEntryLimit=p,fillModel={'type':'bar_close'})


def test_legacy_pending_callback_remains_absent(monkeypatch):
    original=replay.advance_pending_entry_order
    observed=[]
    def wrapped(*args,**kwargs):
        observed.append(kwargs.get('pre_fill_check'))
        return original(*args,**kwargs)
    monkeypatch.setattr(replay,'advance_pending_entry_order',wrapped)
    run(fixture())
    assert observed and all(callback is None for callback in observed)
