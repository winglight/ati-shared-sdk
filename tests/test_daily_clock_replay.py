"""Synthetic calendar/source receipts; actual shared graph and economic replay."""
import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from ati_shared_sdk.common.market_data.daily_execution_clock import build_daily_minute_proof, digest
from ati_shared_sdk.common.market_data.references import encode_reference_locator
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.historical_runtime import prepared, session_policy, entry_budget
from ati_shared_sdk.common.historical_runtime.session_equity import ResearchSessionEquity, overnight_equity_allowed
from ati_shared_sdk.common.historical_runtime.contracts import HistoricalReplayPolicies
from ati_shared_sdk.common.historical_runtime.economics import frozen_entry_quantities
from ati_shared_sdk.common.historical_runtime.owner_helpers import normalize_utc_datetime
from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
from ati_shared_sdk.common.historical_runtime.daily_clock import DailyReplayClock, opening_view, bind_daily_signal
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def dt(s):return datetime.fromisoformat(s.replace('Z','+00:00'))
def text(s):return s.isoformat().replace('+00:00','Z')

def source(first='2025-10-10', half_day=False, warmup_days=0):
    days=[]; bars=[]; start=dt(first+'T00:00:00Z')
    origin=start-timedelta(days=warmup_days)
    for i in range(-warmup_days,6):
        label=start+timedelta(days=i); day=label.date().isoformat(); slots=[]
        if (i < 0 and label.weekday() < 5) or (i >= 0 and i not in (1,2)):
            opened=(label-timedelta(days=1)).replace(hour=17,tzinfo=ZoneInfo('America/Chicago')).astimezone(UTC)
            closed=label.replace(hour=(12 if half_day and i==0 else 16),tzinfo=ZoneInfo('America/Chicago')).astimezone(UTC)
            slots=[dict(openTime=text(opened),closeTime=text(closed))]
            o=100.+10*len(bars); c=o+(1 if len(bars)%2==0 else -1)
            minutes=[]; t=opened
            while t<closed:
                minutes.append((t,o,max(o,c),min(o,c),c,1.));t+=timedelta(minutes=1)
            proof=build_daily_minute_proof(minutes,trade_date_label=text(label),instrument_id='future.MNQ',source_contract='MNQZ5')
            binding=dict(expected_proof_hash=proof['proofHash'],expected_source_minute_hash=proof['sourceMinuteHash'],expected_source_contract='MNQZ5')
            bars.append(dict(timestamp=label,open=o,high=max(o,c),low=min(o,c),close=c,volume=float(len(minutes)),is_closed=True,symbol='MNQ',timeframe='1d',dailyClockProof=proof,
                dailyClockReceipt=dict(proof=proof,binding=binding,ownerHash='a'*64)))
        days.append(dict(tradeDate=day,matchingIntervals=slots))
    cal=dict(schemaVersion='daily-matching-calendar.v1',instrumentId='future.MNQ',calendarId='synthetic-fixture-only',evidenceRef='test:not-production',startDate=origin.date().isoformat(),endDateExclusive=(start+timedelta(days=6)).date().isoformat(),days=days)
    for b in bars:b['dailyClockReceipt']['calendarHash']=digest(cal)
    owner=dict(schemaVersion='daily-clock-owner.v1',dailyClockOwnerRef='fixture-owner',ownerHash='a'*64,sourceVersionId='fixture-source',instrumentId='future.MNQ',startTime=text(origin),endTime=text(start+timedelta(days=6)),calendarHash=digest(cal),calendar=cal,authorizedChain=[dict(startTime=text(origin),endTime=text(start+timedelta(days=6)),sourceContract='MNQZ5')],normalizedMinuteManifestHash='b'*64,provenanceLevel='server_pinned_normalized_minutes')
    for b in bars:b['dailyClockReceipt']['ownerReceiptHash']=digest(owner)
    manifest=dict(referencePreparationComplete=True,readSemanticsVersion='market-bars-read.v2',dailyClockOwnerReceipt=owner,dailyClockProjectionVersion='daily-clock-projection.v1',sourceIdentityPinned=True,endExclusive=True,adjustmentView='raw',sourceDatasetVersions={'MNQ|1d':'fixture-source'},datasetProfiles={'MNQ|1d':dict(sourceVersionId='fixture-source',instrumentId='future.MNQ')})
    return bars,owner,manifest


def harness(first="2025-10-10", half_day=False):
    fixture=Path(__file__).parent/'fixtures'/'prepared_qqq_workflow.json'
    w=json.loads(fixture.read_text());w=json.loads(json.dumps(w).replace('QQQ','MNQ').replace('5m','1d'))
    w['runtimeSpecs']['riskSpec']={'schemaVersion':'strategy-risk-overlay.v3','rules':[]}
    w['runtimeSpecs']['eeSpec']={'schemaVersion':'strategy-exit-lifecycle.v3','rules':[dict(ruleId='reverse',layer='state',semantic='reverse_signal.reduce_then_close',enabled=True,triggerParams={'policy':'close_immediately'})]}
    decision=next(n for n in w['nodes'] if n['type']=='decision.signal_rule_engine')
    decision['config']['direction']='long_short'
    decision['config']['entryRules']=[dict(id='long',side='long',left={'type':'bar','field':'close'},operator='gt',right={'type':'bar','field':'open'}),dict(id='short',side='short',left={'type':'bar','field':'close'},operator='lt',right={'type':'bar','field':'open'})]
    workflow=StrategyStudioWorkflowDefinition.model_validate(w)
    bars,receipt,manifest=source(first,half_day); score=bars[:3]
    request=SimpleNamespace(execution=HistoricalExecutionConfig.model_validate(dict(initialCash=100000,defaultQuantity=1,commissionPerContract=.5,flattenAtEnd=True,dailyExecutionClock=dict(schemaVersion='daily-execution-clock.v1',ownerRef='fixture-owner',sourceVersionId='fixture-source'))),symbols=['MNQ'],timeframe='1d',start_time=score[0]['timestamp'],end_time=score[-1]['timestamp']+timedelta(days=1),unified_runtime_shadow=None,parameters=SimpleNamespace(strategy_inputs={},workflow_variables={}),market_data_snapshot_locator=encode_reference_locator(manifest))
    state=SimpleNamespace(request=request,summary=SimpleNamespace(progress=0,processed_bars=0),daily_equity={},max_drawdown=0.,max_drawdown_pct=0.,persisted_trade_count=0,emitted_signal_count=0,first_signal_time=None,last_signal_time=None,stateful_signal_count=0,stateful_signal_log_count=0)
    for name in ('trades','markers','equity_curve','account_equity_path','account_risk_transitions','drawdown_curve','buy_and_hold_curve','daily_pnl','report_bars','runtime_shadow_features','runtime_shadow_signals'):setattr(state,name,[])
    policies=HistoricalReplayPolicies(session_policy,frozen_entry_quantities,ResearchSessionEquity,overnight_equity_allowed,entry_budget.trading_timezone,entry_budget.limit,normalize_utc_datetime,lambda *a,**k:None,lambda *a,**k:'fixture')
    owner=prepared._PreparedOwner(request,workflow,policies,state,None)
    owner.feature_replay=None
    market=SimpleNamespace(primary_bars=score,primary_symbol='MNQ',primary_timeframe='1d',bars_by_subscription={},subscriptions=[])
    ee=compile_strategy_v3_exit(workflow.runtime_specs.ee_spec,timeframe='1d')
    return owner,request,workflow,market,ee,policies


def test_real_graph_daily_ledger_uses_calendar_open():
    owner,req,w,market,ee,policies=harness()
    original=copy.deepcopy(market.primary_bars)
    result=asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
    assert market.primary_bars==original
    assert owner.state.trades
    trade=owner.state.trades[0]
    assert trade.entry_time==dt('2025-10-12T22:00:00Z')
    assert trade.exit_time==dt('2025-10-13T22:00:00Z')
    assert trade.entry_price==110 and trade.exit_price==120
    assert trade.pnl==19.0


def test_masked_open_and_source_label_unchanged():
    bars,receipt,_=source(); clock=DailyReplayClock(receipt)
    view,previous=clock.view(bars[0],None)
    assert bars[0]['timestamp']==dt('2025-10-10T00:00:00Z')
    opened=opening_view(view)
    assert opened['timestamp']==dt('2025-10-09T22:00:00Z')
    assert opened['high']==opened['low']==opened['close']==opened['open'] and opened['volume']==0
    signal=bind_daily_signal({'action':'BUY'},view)
    assert signal['timestamp']==dt('2025-10-10T22:00:00Z').isoformat()
    assert signal['metadata']['expectedNextBarOpenEpoch']==dt('2025-10-12T22:00:00Z').timestamp()


def test_simulation_audit_validates_owned_daily_label_and_decision_time():
    from ati_shared_sdk.common.historical_runtime.audit import HistoricalReplayAudit

    bars, receipt, _ = source()
    view, _ = DailyReplayClock(receipt).view(bars[0], None)
    label = bars[0]['timestamp']
    observer = HistoricalReplayAudit(start=label, end=label + timedelta(days=1), timeframe='1d')
    signal = bind_daily_signal({'action': 'BUY', 'timestamp': label.isoformat(), 'symbol': 'MNQ'}, view)
    with pytest.raises(ValueError, match='signal_clock_mismatch'):
        observer.source_batch(dict(signal, timestamp=view['timestamp'].isoformat()), view, 0)
    observer = HistoricalReplayAudit(start=label, end=label + timedelta(days=1), timeframe='1d')
    key = observer.source_batch(signal, view, 0)['_backtestCandidates'][0]['sourceSignalKey']
    assert observer.entries[key]['timestamp'] == view['end'].isoformat()
    assert observer.last_clock == label


def test_missing_first_minute_cannot_fall_forward():
    bars,receipt,_=source(); bars[1]['dailyClockProof']['firstMinuteTime']='2025-10-12T22:01:00Z'
    with pytest.raises(ValueError):DailyReplayClock(receipt).view(bars[1],None)


def test_owner_change_between_chunks_rejected():
    bars,receipt,_=source();clock=DailyReplayClock(receipt);_,state=clock.view(bars[0],None);state['ownerHash']='c'*64
    with pytest.raises(ValueError,match='owner_changed'):clock.view(bars[1],state)


@pytest.mark.parametrize('capacity',[1,2,5])
def test_portfolio_daily_ledger(capacity):
    from ati_shared_sdk.common.historical_runtime.entry_capacity import HistoricalEntryCapacitySpec
    owner,req,w,market,ee,policies=harness()
    req.execution.entryCapacitySpec=HistoricalEntryCapacitySpec.model_validate(dict(schemaVersion='historical-entry-capacity.v1',maxConcurrentEntries=capacity,perEntryQuantity=1,directionPolicy='single_direction',oppositeSignalPolicy='close_only_when_enabled'))
    result=asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=policies))
    assert owner.state.trades[0].entry_time==dt('2025-10-12T22:00:00Z')
    assert owner.state.trades[0].exit_time==dt('2025-10-13T22:00:00Z')
    assert owner.state.trades[0].pnl==19.0
    assert not result.entry_capacity.open_positions


def test_full_vs_chunked_clock_and_ledger():
    one,_,w,m,ee,p=harness()
    asyncio.run(replay_history_batch(one,'fixture',w,m,ee,policies=p))
    split,_,w,m,ee,p=harness();bars=m.primary_bars
    async def run():
        m.primary_bars=bars[:1]
        session=await replay_history_batch(split,'fixture',w,m,ee,policies=p,final_chunk=False,total_bars=3)
        m.primary_bars=bars[1:]
        return await replay_history_batch(split,'fixture',w,m,ee,policies=p,session=session,total_bars=3)
    asyncio.run(run())
    assert [(t.entry_time,t.exit_time,t.entry_price,t.exit_price,t.pnl) for t in one.state.trades]==[(t.entry_time,t.exit_time,t.entry_price,t.exit_price,t.pnl) for t in split.state.trades]


def test_legacy_serialization_does_not_add_daily_contract():
    assert 'dailyExecutionClock' not in HistoricalExecutionConfig().model_dump()
    with pytest.raises(ValueError):HistoricalExecutionConfig.model_validate(dict(fillModel={'type':'bar_close'},dailyExecutionClock=dict(schemaVersion='daily-execution-clock.v1',ownerRef='o',sourceVersionId='s')))


@pytest.mark.parametrize('first,expected', [('2025-03-07','2025-03-09T22:00:00Z'),('2025-10-31','2025-11-02T23:00:00Z')])
def test_real_replay_dst_uses_frozen_calendar(first,expected):
    owner,req,w,market,ee,p=harness(first)
    asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=p))
    assert owner.state.trades[0].entry_time==dt(expected)
    assert owner.state.trades[0].pnl==19.0


def test_halfday_publication_wait_and_no_lookahead_in_open_risk():
    owner,req,w,market,ee,p=harness(half_day=True)
    snapshots=[]; original=owner._evaluate_pending_order_risk
    def observe(*args,**kwargs):
        bar=args[2];snapshots.append(copy.deepcopy(bar));return original(*args,**kwargs)
    owner._evaluate_pending_order_risk=observe
    asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=p))
    assert market.primary_bars[0]['dailyClockProof']['lastMinuteTime']=='2025-10-10T16:59:00Z'
    assert market.primary_bars[0]['dailyClockProof']['availableAt']=='2025-10-10T22:00:00Z'
    assert snapshots
    assert all(b['high']==b['low']==b['close']==b['open'] and b['volume']==0 for b in snapshots)
    assert owner.state.trades[0].pnl==19.0


def test_flat_final_bar_without_next_calendar_is_not_blocked():
    bars,receipt,_=source();clock=DailyReplayClock(receipt)
    view,_=clock.view(bars[-1],None)
    assert bind_daily_signal({'_backtestCandidates':[]},view)=={'_backtestCandidates':[]}
    with pytest.raises(ValueError,match='next_calendar_scope_missing'):bind_daily_signal({'action':'BUY'},view,require_expected=True)


def test_daily_limit_signal_is_rejected_not_silently_repriced():
    owner,req,w,market,ee,p=harness()
    original=owner._try_compute_fast_signals
    def limits(*args,**kwargs):
        rows=original(*args,**kwargs)
        for row in rows or []:
            if row is not None:
                row['orderType']='LMT';row['entryPrice']=100.
                for candidate in row.get('_backtestCandidates',[]):candidate.update(orderType='LMT',entryPrice=100.)
        return rows
    owner._try_compute_fast_signals=limits
    with pytest.raises(ValueError,match='only_market_next_open_supported'):
        asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=p))
    assert owner.state.trades==[]


def test_legacy_checkpoint_can_restore_without_daily_field():
    from ati_shared_sdk.common.historical_runtime.state import _ReplaySession
    session=_ReplaySession(cash=1.,point_value=2.,equity_peak=1.)
    state=session.__getstate__();state['state'].pop('daily_clock_previous')
    restored=object.__new__(_ReplaySession);restored.__setstate__(state)
    assert restored.daily_clock_previous is None



def test_open_view_drops_delayed_publication_and_future_custom_fields():
    bars,receipt,_=source();view,_=DailyReplayClock(receipt).view(bars[0],None)
    before=opening_view(view)
    view['end']=dt('2025-10-12T21:59:00Z')
    view['_dailyClock']['available']=view['end']
    view['future_feature']=999
    view['revisionAvailableAt']='2025-10-12T21:59:00Z'
    view['high']=9999
    assert opening_view(view)==before
    assert set(before)=={'timestamp','open','high','low','close','volume','symbol','timeframe'}


def test_daily_admission_does_not_add_timeframe_to_available_at(monkeypatch):
    owner,req,w,market,ee,p=harness();calls=[];original=session_policy.entry_time
    def observe(execution,timestamp,timeframe,**kwargs):
        calls.append((timestamp,kwargs.get('at_close',False)))
        return original(execution,timestamp,timeframe,**kwargs)
    monkeypatch.setattr(session_policy,'entry_time',observe)
    asyncio.run(replay_history_batch(owner,'fixture',w,market,ee,policies=p))
    assert (dt('2025-10-10T22:00:00Z'),False) in calls
    assert not any(at_close for _,at_close in calls)


@pytest.mark.parametrize('kind',['no_overnight_positions','market_close_protection','max_position_age'])
def test_minute_deadline_risk_explicitly_unsupported_not_faked(kind):
    from ati_shared_sdk.common.historical_runtime.daily_clock import require_daily_execution_capabilities
    _,req,_,_,ee,_=harness()
    with pytest.raises(ValueError,match='unsupported_intraday'):
        require_daily_execution_capabilities(req,{'enabled':True,'rules':{'position':[{'type':kind,'enabled':True}]}},ee)
    require_daily_execution_capabilities(req,{'enabled':True,'rules':{'position':[{'type':kind,'enabled':False}]}},ee)


def test_native_risk_admission_is_not_blanket_disabled():
    from ati_shared_sdk.common.historical_runtime.daily_clock import require_daily_execution_capabilities
    _,req,_,_,ee,_=harness()
    require_daily_execution_capabilities(req,{'enabled':True,'rules':{'preEntry':[{'type':'max_order_quantity','enabled':True,'params':{'maxQuantity':1}}]}},ee)


def test_intraday_ee_deadline_cannot_be_daily_price_liquidation():
    from ati_shared_sdk.common.historical_runtime.daily_clock import require_daily_execution_capabilities
    _,req,_,_,_,_=harness()
    ee=SimpleNamespace(strategy_ee_spec=SimpleNamespace(layers=SimpleNamespace(risk=[SimpleNamespace(type='timeStop',enabled=True,params={'maxSeconds':60})],profit=[],state=[])))
    with pytest.raises(ValueError,match='unsupported_intraday_ee_deadline'):require_daily_execution_capabilities(req,{},ee)
    ee.strategy_ee_spec.layers.risk[0].params={'maxBars':2}
    require_daily_execution_capabilities(req,{},ee)



def test_barcount_label_cannot_hide_seconds_deadline():
    from ati_shared_sdk.common.historical_runtime.daily_clock import require_daily_execution_capabilities
    _,req,_,_,_,_=harness()
    ee=SimpleNamespace(strategy_ee_spec=SimpleNamespace(layers=SimpleNamespace(risk=[SimpleNamespace(type='timeStop',enabled=True,params={'mode':'bar_count','maxSeconds':60,'maxBars':2})],profit=[],state=[])))
    with pytest.raises(ValueError,match='unsupported_intraday_ee_deadline'):require_daily_execution_capabilities(req,{},ee)
