"""BUG736: real missing-bar intervals, no calendar, no invented execution."""
from copy import deepcopy
from datetime import datetime, timedelta
import asyncio
import json
import pytest
from ati_shared_sdk.common.next_open_schedule import StrategyNextObservedOpen
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.order_lifecycle import (
    create_pending_exit_order, advance_pending_exit_order, PendingExitOrder,
    create_pending_entry_order, advance_pending_entry_order)

POLICY={'schemaVersion':'strategy-next-observed-open.v1'}
def epoch(t): return datetime.fromisoformat(t.replace('Z','+00:00')).timestamp()
def sig(): return {'symbol':'MNQ','action':'SELL','quantity':1.,'metadata':{
    'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':epoch('2020-09-07T17:00:00Z')}}
def bar(t='2020-09-07T22:00:00Z',price=100.):
    return {'timestamp':t,'open':price,'high':110.,'low':90.,'close':103.}
def pending(**kw):
    return create_pending_exit_order({'symbol':'MNQ','side':'LONG','quantity':1.,'ownerRouteKey':'lot'},sig(),
        order_spec={'orderType':'MKT',**kw},bar_index=4,timestamp='2020-09-07T17:00:00Z',
        next_open_schedule=StrategyNextObservedOpen(**POLICY))[0]

def test_labor_day_gap_uses_real_reopen_price_time_and_preserves_checkpoint():
    original=sig(); before=deepcopy(original)
    bound=StrategyNextObservedOpen(**POLICY).bind(original,created_at="2020-09-07T17:00:00Z",symbol="MNQ")
    assert bound["metadata"]["nextBarOpenContract"]=="next_observed_open.v1"
    p=pending(); p=PendingExitOrder.model_validate_json(p.model_dump_json())
    assert original==before
    _,event=advance_pending_exit_order(p,bar('2020-09-07T16:55:00Z'),bar_index=4)
    assert event is None and p.remaining_quantity==1
    _,event=advance_pending_exit_order(p,bar(),bar_index=5)
    assert epoch(event.timestamp)==epoch('2020-09-07T22:00:00Z') and event.price==100.
    assert p.owner_route_key=='lot' and p.signal['metadata']['expectedNextBarOpenEpoch']==epoch('2020-09-07T17:00:00Z')
    assert advance_pending_exit_order(p,bar(),bar_index=5)[1] is None

@pytest.mark.parametrize('value',[None,float('nan'),float('inf'),True])
def test_missing_real_open_never_substitutes_close(value):
    with pytest.raises(ValueError,match='requires_finite_open'):
        advance_pending_exit_order(pending(),{**bar(),'open':value},bar_index=5)

def test_entry_gap_and_risk_or_explicit_ttl_still_apply():
    def entry(): return create_pending_entry_order({**sig(),'action':'BUY'},order_spec={'orderType':'MKT'},
        bar_index=4,timestamp='2020-09-07T17:00:00Z',next_open_schedule=StrategyNextObservedOpen(**POLICY))[0]
    _,event=advance_pending_entry_order(entry(),bar(),bar_index=5)
    assert event.price==100. and epoch(event.timestamp)==epoch('2020-09-07T22:00:00Z')
    _,event=advance_pending_entry_order(entry(),bar(),bar_index=5,risk_decisions=[{'action':'REJECT','reason':'risk'}])
    assert event.state=='REJECTED'
    _,event=advance_pending_exit_order(pending(exit={'maxAgeSeconds':60}),bar(),bar_index=5)
    assert event.state=='EXPIRED'

@pytest.mark.parametrize('extra',[{'closures':[]},{'timezone':'America/Chicago'},{'schemaVersion':'unknown'}])
def test_typed_revision_has_no_calendar_or_unknown_inputs(extra):
    with pytest.raises(ValueError): HistoricalExecutionConfig(strategyNextOpenSchedule={**POLICY,**extra})

def test_legacy_serialization_stays_absent_and_bound_daily_clock_not_overridden():
    assert 'strategyNextOpenSchedule' not in HistoricalExecutionConfig().model_dump(by_alias=True)
    p=StrategyNextObservedOpen(**POLICY)
    source=sig();source['metadata']['dailyExecutionClock']={}
    with pytest.raises(ValueError,match='cannot override'):p.bind(source,created_at='2020-09-07T17:00:00Z',symbol='MNQ')

@pytest.mark.parametrize('split',[False,True])
@pytest.mark.parametrize('reopen',['2020-09-07T17:00:00Z','2020-09-07T22:00:00Z','2020-09-08T13:30:00Z','2020-09-14T13:30:00Z',None])
def test_real_replay_gap_open_pnl_fees_and_batch_boundaries(split,reopen):
    from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
    from test_prepared_historical_replay import fixture
    args=fixture('reverse'); workflow=json.loads(json.dumps(args['workflow']).replace('QQQ','MNQ'))
    workflow['workflowConfig'].update(stateful=False,evaluationMode='vectorized')
    stamps=['2020-09-07T16:40:00Z','2020-09-07T16:45:00Z','2020-09-07T16:50:00Z','2020-09-07T16:55:00Z']+([reopen] if reopen else [])
    rows=[dict(timestamp=t,symbol='MNQ',timeframe='5m',is_closed=True,open=100. if i<4 else 90.,
        high=101.,low=89.,close=100.,volume=10.) for i,t in enumerate(stamps)]
    signals=[]
    for i,a in [(0,'BUY'),(3,'SELL')]:
        t=datetime.fromisoformat(stamps[i].replace('Z','+00:00'))
        signals.append(dict(symbol='MNQ',timestamp=t,action=a,intent='OPEN',quantity=1.,metadata={
            'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':(t+timedelta(minutes=5)).timestamp()}))
    r=HistoricalReplayRunner(run_id='observed-gap',workflow=workflow,execution={**args['execution'],
        'strategyNextOpenSchedule':POLICY,'flattenAtEnd':False,'slippageModel':{'type':'fixed_ticks','ticks':1,'tickSize':.25}},
        start=datetime.fromisoformat(stamps[0].replace('Z','+00:00')),
        end=datetime.fromisoformat((reopen or stamps[-1]).replace('Z','+00:00'))+timedelta(minutes=5),signals=signals)
    batches=([rows[:2],rows[2:]] if reopen is None else [rows[:4],rows[4:]]) if split else [rows]
    if reopen is None:
        # Existing complete-trade audit refuses an unresolved open lot when
        # flattenAtEnd is disabled. It must not cure that by inventing an exit.
        with pytest.raises(ValueError,match='shared_replay_audit_failed:filledEntryConservation'):
            asyncio.run(r.run(batches,total_bars=len(rows)))
        assert r.state.trades==[]
        return
    out=asyncio.run(r.run(batches,total_bars=len(rows)))
    assert out['processedBars']==len(rows) and out['causalEvidence']['status']=='PASS'
    assert len(out['tradeEvents'])==1
    trade=out['tradeEvents'][0]
    assert epoch(trade['exitTime'])==epoch(reopen) and trade['exitPrice']==89.75
    assert trade['commission']>0 and trade['pnl']<0


def test_no_following_bar_keeps_exit_pending_without_a_price_or_calendar():
    p=pending()
    restored=PendingExitOrder.model_validate_json(p.model_dump_json())
    assert restored.state=="PENDING_ORDER" and restored.remaining_quantity==1
    # No advance call means no fabricated event; an earlier/replayed bar also
    # cannot stand in for the missing opening quote.
    _,event=advance_pending_exit_order(restored,bar("2020-09-07T16:55:00Z"),bar_index=5)
    assert event is None and restored.remaining_quantity==1


def test_explicit_next_observed_contract_preserves_lower_bound_and_requires_market():
    source=sig();source["metadata"]["nextBarOpenContract"]="next_observed_open.v1"
    p,_=create_pending_entry_order(source,order_spec={"orderType":"MKT"},bar_index=1,
        timestamp="2020-09-07T16:55:00Z")
    _,event=advance_pending_entry_order(p,bar("2020-09-07T16:56:00Z"),bar_index=2)
    assert event is None
    with pytest.raises(ValueError,match="requires_market_order"):
        create_pending_entry_order({**source,"limitPrice":99.},order_spec={"orderType":"LMT"},bar_index=1,
            timestamp="2020-09-07T16:55:00Z")

@pytest.mark.parametrize('limit_kind',['daily','session'])
@pytest.mark.parametrize('new_period',[False,True])
@pytest.mark.parametrize('split',[False,True])
def test_count_limit_checked_at_actual_open_not_signal_period(limit_kind,new_period,split):
    from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
    from test_prepared_historical_replay import fixture
    args=fixture('reverse');workflow=json.loads(json.dumps(args['workflow']).replace('QQQ','MNQ'))
    workflow['workflowConfig'].update(stateful=False,evaluationMode='vectorized')
    # One filled/closed lot consumes the first period. The second signal is
    # still in that period; only its next real bar establishes the fill period.
    stamps=['2020-09-07T16:40:00Z','2020-09-07T16:45:00Z','2020-09-07T16:50:00Z','2020-09-07T16:55:00Z']
    next_open=('2020-09-08T13:30:00Z' if limit_kind=='daily' else '2020-09-07T22:00:00Z') if new_period else '2020-09-07T16:45:00Z'
    if not new_period:
        stamps=['2020-09-07T16:20:00Z','2020-09-07T16:25:00Z','2020-09-07T16:30:00Z','2020-09-07T16:35:00Z']
    t=datetime.fromisoformat(next_open.replace('Z','+00:00'))
    stamps += [t.isoformat(),(t+timedelta(minutes=5)).isoformat(),(t+timedelta(minutes=10)).isoformat()]
    rows=[dict(timestamp=t,symbol='MNQ',timeframe='5m',is_closed=True,open=100.,high=101.,low=99.,close=100.,volume=10.) for t in stamps]
    signals=[]
    for i,a in [(0,'BUY'),(2,'SELL'),(3,'BUY'),(5,'SELL')]:
        at=datetime.fromisoformat(stamps[i].replace('Z','+00:00'))
        signals.append(dict(symbol='MNQ',timestamp=at,action=a,intent='OPEN',quantity=1.,metadata={
            'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':(at+timedelta(minutes=5)).timestamp()}))
    execution={**args['execution'],'strategyNextOpenSchedule':POLICY,'flattenAtEnd':True}
    if limit_kind=='daily':
        execution['strategyEntryCountLimit']={'schemaVersion':'strategy-entry-count-limit.v1',
            'maxFilledEntriesPerTradingDay':1,'timezone':'America/Chicago'}
    else:
        from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_matching_sessions
        calendar=cme_equity_matching_sessions('future.MNQ',datetime.fromisoformat(stamps[0].replace('Z','+00:00')),t+timedelta(minutes=15))
        execution['strategySessionEntryLimit']={'schemaVersion':'strategy-session-entry-limit.v1',
            'maxFilledEntriesPerSession':1,'timezone':'America/Chicago','instrumentId':'future.MNQ',
            'calendarProfile':'CME_EQUITY_GLOBEX_ETH','calendarVersion':calendar['calendarVersion'],
            'calendarEvidenceHash':calendar['evidenceHash'],'sessions':calendar['sessions']}
    r=HistoricalReplayRunner(run_id='count-gap',workflow=workflow,execution=execution,
        start=datetime.fromisoformat(stamps[0].replace('Z','+00:00')),end=t+timedelta(minutes=15),signals=signals)
    out=asyncio.run(r.run([rows[:4],rows[4:]] if split else [rows],total_bars=len(rows)))
    trades=out['tradeEvents']
    assert len(trades)==(2 if new_period else 1)
    if new_period: assert epoch(trades[1]['entryTime'])==epoch(next_open)
    assert out['causalEvidence']['status']=='PASS'


def test_pending_daily_reservation_restores_and_excludes_only_self_before_fill():
    from ati_shared_sdk.common.filled_entry_budget import FilledEntryBudget
    budget=FilledEntryBudget(timezone_name='America/Chicago')
    assert budget.reserve('pending','2020-09-07T16:55:00Z',limit=0)
    restored=FilledEntryBudget.restore(budget.snapshot())
    assert restored.has_capacity('2020-09-08T13:30:00Z',limit=1,exclude_order_id='pending')
    assert not restored.has_capacity('2020-09-08T13:30:00Z',limit=1,exclude_order_id='other')
    assert restored.record_fill('pending','2020-09-08T13:30:00Z',quantity=1.)
    assert not restored.record_fill('pending','2020-09-08T13:30:00Z',quantity=1.)
    assert restored.counts()=={'2020-09-08':1}
    assert not restored.has_capacity('2020-09-08T14:00:00Z',limit=1)
