from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import pickle
import pytest
from ati_shared_sdk.common.source_execution_contract import SourceExecutionContract, SourceExecutionHistoryBinding
from ati_shared_sdk.common.historical_runtime.source_execution import (
    SourceExecutionState, position_id,
)
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.historical_runtime.state import _OpenPosition, _ReplaySession

ORIGIN=datetime(2026,1,5,15,30,tzinfo=UTC)
def contract():
    from ati_shared_sdk.common.source_execution_contract import SOURCE_HASH, SOURCE_CODE_HASH
    return SourceExecutionContract(sourceHash=SOURCE_HASH,sourceCodeHash=SOURCE_CODE_HASH,instrumentId='future.MNQ')
def binding(c):
    return SourceExecutionHistoryBinding(historyOrigin=ORIGIN,historySourceVersionId='verified-synthetic-v1',sourceManifestHash='1'*64,contractHash=c.contract_hash)
def source():
    c=contract();return SourceExecutionState(c,binding(c))
def bar(i=0, **overrides):
    return dict(timestamp=ORIGIN+timedelta(minutes=5*i),open=100.,high=101.,low=99.,close=100.,**{}) | overrides
def position(side='LONG', price=100.):
    return _OpenPosition('MNQ',side,1,ORIGIN,price)
def ready():
    s=source()
    for i in range(14):
        s.atr.update(bar(i)['timestamp'],101.,99.,100.)
        s.signals.update(bar(i)['timestamp'],100.)
    return s

def test_legacy_checkpoint_and_model_remain_absent():
    assert 'sourceExecutionContract' not in HistoricalExecutionConfig().model_dump()
    state=_ReplaySession(10000.,2.,10000.)
    assert 'sourceExecution' not in state.__getstate__()
    assert 'source_execution' not in state.__getstate__()['state']
    assert pickle.loads(pickle.dumps(state)).source_execution is None

@pytest.mark.parametrize("quantity", [1.0, 2.0])
def test_simulation_reconciles_the_live_source_position_with_its_applied_fill(quantity):
    from ati_shared_sdk.common.historical_runtime.audit import HistoricalReplayAudit

    closed = ORIGIN + timedelta(minutes=5)
    audit = HistoricalReplayAudit(start=ORIGIN, end=closed, timeframe="5m")
    rows = audit.source_batch({"action": "BUY", "symbol": "MNQ", "timestamp": ORIGIN}, bar(), 0)
    signal = rows["_backtestCandidates"][0]
    key = signal["sourceSignalKey"]
    audit.risk(signal, allowed=True)
    audit.account_observed()
    audit.fill(key, quantity=1.0, price=100.0, timestamp=closed)
    held = _OpenPosition("MNQ", "LONG", quantity, closed, 100.0, entry_order={"sourceSignalKey": key})

    evidence = audit.seal(expected_bars=1, trades=[], orders=[{"sourceSignalKey": key, "status": "simulated"}],
                          terminal_source_position=held)

    assert evidence.causal["checks"]["filledEntryConservation"] == (quantity == 1.0)
    assert evidence.causal["sharedReplayProof"]["terminalOpenPosition"]["sourceSignalKey"] == key

@pytest.mark.parametrize('field,value',[('initialCash',100000),('flattenAtEnd',True),('defaultQuantity',2),('commissionPerContract',0),('fillModel',{'type':'next_bar_open'}),('maxHoldingBars',1)])
def test_task_defaults_cannot_replace_source(field,value):
    c=contract()
    args=dict(sourceExecutionContract=c,initialCash=10000,flattenAtEnd=False,defaultQuantity=1,
        commissionModel='cash_per_contract',commissionPerContract=.5,slippageModel={'type':'fixed_ticks','ticks':0},fillModel={'type':'bar_close'})
    HistoricalExecutionConfig(**args)
    with pytest.raises(ValueError):HistoricalExecutionConfig(**(args|{field:value}))

def test_checkpoint_atr_binding_and_bracket_tamper():
    s=ready();snap=s.snapshot();assert SourceExecutionState.restore(snap,s.contract,s.binding).snapshot()==snap
    snap['bindingHash']='0'*64
    with pytest.raises(ValueError,match='checkpoint'):SourceExecutionState.restore(snap,s.contract,s.binding)

def test_effective_bracket_ohlc_path_and_gap():
    from ati_shared_sdk.common.source_execution_contract import project_atr_bracket
    s=ready();p=position();s.bracket=project_atr_bracket(s.contract,side='long',average_price=100.,atr=2.,position_id=position_id(p),evaluated_at=bar(14)['timestamp'])
    assert s.old_protection_fill(p,bar(14,open=96.,high=104.,low=95.))[:2]==(96.,'source_stop')
    assert s.old_protection_fill(p,bar(14,open=101.,high=104.,low=97.))[:2]==(103.2,'source_target')
    with pytest.raises(ValueError,match='ambiguous'):s.old_protection_fill(p,bar(14,open=100.,high=104.,low=96.))

def test_no_post_fill_protection_and_no_wrong_side_transfer():
    from ati_shared_sdk.common.source_execution_contract import project_atr_bracket
    s=ready();p=position()
    s.after_close(p,None);assert s.bracket is None
    old=project_atr_bracket(s.contract,side='long',average_price=100.,atr=2.,position_id=position_id(p),evaluated_at=bar(14)['timestamp'])
    s.after_close(position('SHORT'),old);assert s.bracket is None

@pytest.mark.parametrize('scored',[False,True])
@pytest.mark.parametrize('frozen,early_start',[(False,False),(False,True),(True,False),(True,True),(False,'later')])
@pytest.mark.parametrize('split',[False,True])
def test_native_source_owner_reverse_costs_checkpoint_and_no_early_bracket(monkeypatch, split, frozen, early_start, scored, native_execution=None, close_bracket=False, close_collision=False):
    # Cash prepared ingress is only a synthetic fixture. Futures binding is
    # installed at the actual native replay call; no production receipt claim.
    from test_prepared_historical_replay import fixture, run
    from ati_shared_sdk.common.historical_runtime import prepared, replay
    from ati_shared_sdk.common.source_execution_contract import build_source_execution_ee_rule
    c=native_execution.sourceExecutionContract if native_execution else contract()
    b=native_execution.sourceExecutionHistoryBinding if native_execution else binding(c)
    args=fixture();states=[];trades=[]
    prices=[100+i*.1 for i in range(25)]+[100,104,155 if close_bracket else 104.1]
    # The 4-point jump on bar 26 clears the refreshed short ATR stop
    # when there is a narrow range leading up to the real long reversal.
    half_range = .25 if close_collision else 10.
    rows=[bar(i,open=p,high=p+half_range,low=p-half_range,close=p,volume=100.,is_closed=True,symbol='MNQ',timeframe='5m') for i,p in enumerate(prices)]
    if close_collision:
        s = SourceExecutionState(c, b)
        for row in rows[:26]:
            s.atr.update(row['timestamp'], row['high'], row['low'], row['close'])
            s.signals.update(row['timestamp'], row['close'])
        held = position('SHORT', 100.)
        refreshed_atr = deepcopy(s.atr).update(rows[26]['timestamp'], rows[26]['high'], rows[26]['low'], rows[26]['close'])
        from ati_shared_sdk.common.source_execution_contract import project_atr_bracket
        refreshed = project_atr_bracket(c, side='short', average_price=100., atr=refreshed_atr,
            position_id=position_id(held), evaluated_at=rows[27]['timestamp'])
        assert rows[26]['close'] > refreshed.stop_price
        assert s.signals.update(rows[26]['timestamp'], rows[26]['close']).long_signal
    async def capture(owner,run_id,workflow,market,ee,**kwargs):
        owner.request.symbols=['MNQ'];owner.request.start_time=(ORIGIN-timedelta(hours=12) if early_start is True else ORIGIN+timedelta(minutes=30) if early_start=='later' else ORIGIN);owner.request.end_time=rows[-1]['timestamp']+timedelta(minutes=5)
        owner.request.execution=HistoricalExecutionConfig(sourceExecutionContract=c,sourceExecutionHistoryBinding=b,
            initialCash=10000,defaultQuantity=1,commissionModel='cash_per_contract',commissionPerContract=.5,
            fillModel={'type':'bar_close'},slippageModel={'type':'fixed_ticks','ticks':0},flattenAtEnd=False)
        if native_execution:
            owner.request.execution=native_execution
        if scored and native_execution is None:
            from ati_shared_sdk.common.source_scoring import SourceScoringContract
            owner.request.execution.sourceScoringContract=SourceScoringContract(
                historyBindingHash=b.binding_hash,frozenAuthorizationHash='b'*64,
                authorizedReadStart=ORIGIN,authorizedReadEndExclusive=owner.request.end_time,
                historyOrigin=ORIGIN,scoreStart=rows[26]['timestamp'],scoreEndExclusive=owner.request.end_time)
        if frozen:
            owner.request.execution.researchSessionWindows=[dict(date='2026-01-05',startTime=ORIGIN.isoformat(),
                endTime=owner.request.end_time.isoformat(),sessionOpen=ORIGIN.isoformat(),sessionClose=owner.request.end_time.isoformat())]
        owner._point_value=lambda symbol:2
        owner._effective_risk_spec=lambda *a:{'rules':{}}
        workflow.metadata={'sourceExecutionContract':c.model_dump(mode='json'),'sourceExecutionContractHash':c.contract_hash}
        workflow.runtime_specs.ee_spec={'rules':[build_source_execution_ee_rule(c)]}
        from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
        ee=ExitEngineSpec(strategyEESpec={'layers':{'state':[dict(ruleId='source-pine-atr-bracket',
            layer='state',type='sourceExecution',enabled=True,params=build_source_execution_ee_rule(c)['triggerParams'])]}})

        market.primary_bars=rows
        market.source_execution_history_receipt=dict(schemaVersion='source-execution-history-receipt.v1',
            historyOrigin=ORIGIN.isoformat(),historySourceVersionId=b.historySourceVersionId,sourceManifestHash=b.sourceManifestHash,symbol='MNQ',timeframe='5m')
        # If generic graph/cached signals are consulted, the test fails.
        owner._try_compute_fast_signals=lambda *a,**k: (_ for _ in ()).throw(AssertionError('generic graph used'))
        if split:
            left=SimpleNamespace(**vars(market));left.primary_bars=rows[:26]
            state=await replay.replay_history_batch(owner,run_id,workflow,left,ee,**(kwargs|{'final_chunk':False}))
            assert state.position.side=='SHORT' and state.source_execution.bracket is None
            assert state.cash==9999.5
            state=pickle.loads(pickle.dumps(state))
            right=SimpleNamespace(**vars(market));right.primary_bars=rows[26:]
            state=await replay.replay_history_batch(owner,run_id,workflow,right,ee,state,**kwargs)
        else:
            state=await replay.replay_history_batch(owner,run_id,workflow,market,ee,**kwargs)
        assert state.source_execution.accounting['cash']==(10092. if close_bracket else 9990.5)
        states.append(state);trades.extend(owner._state(run_id).trades);return state
    monkeypatch.setattr(prepared,'replay_history_batch',capture)
    if close_bracket:
        run(args)
        assert states[0].position is None and states[0].source_execution.bracket is None
        assert [(trade.exit_price, trade.exit_reason, trade.pnl) for trade in trades] == [
            (104, 'source_reverse', -9), (155, 'source_target', 101),
        ]
        assert trades[-1].exit_time == rows[-1]['timestamp'] + timedelta(minutes=5)
        return
    with pytest.raises(ValueError,match='source_execution_conflicting_policy' if frozen else 'daily_report_position_not_flat'):
        run(args)
    if frozen:
        assert states==[] and trades==[]
        return
    assert states[0].position.side=='LONG' and states[0].position.quantity==1
    assert states[0].cash==9990.5 # short loss 8 + closed roundtrip1 + new entry0.5
    assert len(trades)==1 and trades[0].pnl==-9
    if close_collision:
        assert (trades[0].exit_reason, trades[0].exit_price) == ('source_reverse', 104.)
        assert trades[0].exit_time == rows[26]['timestamp'] + timedelta(minutes=5)
    assert states[0].source_execution.bracket is not None
    assert states[0].source_execution.bracket.position_id==position_id(states[0].position)
    if scored:
        score=states[0].source_execution.scoring.report()
        # The short entry was in the prefix; only the scored long reversal's
        # entry intent and its two actual fills belong to window activity.
        assert score['activityCounts']=={'signals':1,'entrySignals':1,'filledOrders':2}
        assert score['baseline']['equity']==9991.5
        assert score['netPnl']==pytest.approx(-.8)
        assert score['closedTradeAttributions'][0]['lifecyclePnl']==-9
        assert score['closedTradeAttributions'][0]['windowPnl']==-.5
        saved=states[0].source_execution.snapshot()
        for key in ('signals','entrySignals','filledOrders'):
            damaged=deepcopy(saved)
            damaged['scoring']['activityCounts'][key]+=1
            with pytest.raises(ValueError,match='activity'):
                SourceExecutionState.restore(damaged,c,b,states[0].source_execution.scoring.contract,
                    calendar=native_execution.sourceScoreCalendar if native_execution else None)
        wrong=__import__('copy').deepcopy(saved)
        wrong['scoring']['ending']['cash']+=1
        with pytest.raises(ValueError,match='source_scoring_checkpoint_accounting_mismatch'):
            SourceExecutionState.restore(wrong,c,b,states[0].source_execution.scoring.contract,
                calendar=native_execution.sourceScoreCalendar if native_execution else None)


@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_current_atr_replaces_both_sides_wider_and_narrower(side):
    s=ready();p=position(side)
    _,first,_=s.evaluate_close(p,bar(14),bar(15)['timestamp'])
    _,wide,_=s.evaluate_close(p,bar(15,high=110.,low=90.),bar(16)['timestamp'])
    _,tight,_=s.evaluate_close(p,bar(16,high=100.1,low=99.9),bar(17)['timestamp'])
    assert abs(wide.stop_price-100)>abs(first.stop_price-100)
    assert abs(wide.target_price-100)>abs(first.target_price-100)
    assert abs(tight.stop_price-100)<abs(wide.stop_price-100)
    assert abs(tight.target_price-100)<abs(wide.target_price-100)
    s.after_close(p,tight)
    assert s.bracket==tight


@pytest.mark.parametrize(('side', 'close', 'reason'), [
    ('LONG', 120., 'source_target'), ('LONG', 80., 'source_stop'),
    ('SHORT', 120., 'source_stop'), ('SHORT', 80., 'source_target'),
])
def test_lone_marketable_bracket_fills_on_close(side, close, reason):
    s = ready()
    current = bar(14, high=max(101., close), low=min(99., close), close=close)
    assert s.evaluate_close(position(side), current, bar(15)['timestamp']) == (None, None, reason)


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
@pytest.mark.parametrize('kind', ['STOP', 'TARGET'])
@pytest.mark.parametrize('same_side_signal', [False, True])
def test_lone_protection_fills_when_close_equals_trigger(side, kind, same_side_signal):
    state, current = close_at_trigger(side, kind)
    state.signals = SimpleNamespace(update=lambda *_: SimpleNamespace(
        long_signal=same_side_signal and side == 'LONG',
        short_signal=same_side_signal and side == 'SHORT',
    ))
    assert state.evaluate_close(position(side), current, bar(15)['timestamp']) == (
        None, None, 'source_stop' if kind == 'STOP' else 'source_target',
    )


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
@pytest.mark.parametrize('kind', ['STOP', 'TARGET'])
@pytest.mark.parametrize('through', [False, True])
@pytest.mark.parametrize('signal_case', ['opposite', 'none', 'same_side'])
def test_tradingview_marketable_close_order_matrix(side, kind, through, signal_case):
    state, current = close_at_trigger(side, kind)
    if through:
        # For a long, a stop is crossed downward and a target upward;
        # the directions are mirrored for a short.
        current['close'] += .25 if (side == 'LONG') == (kind == 'TARGET') else -.25
    state.signals = SimpleNamespace(update=lambda *_: SimpleNamespace(
        long_signal=signal_case == ('same_side' if side == 'LONG' else 'opposite'),
        short_signal=signal_case == ('same_side' if side == 'SHORT' else 'opposite'),
    ))
    signal, bracket, exit_reason = state.evaluate_close(position(side), current, bar(15)['timestamp'])
    assert bracket is None
    if signal_case == 'opposite':
        assert exit_reason is None
        assert (signal['side'], signal['action'], signal['quantity'], signal['orderType']) == (
            ('SHORT', 'SELL', 1, 'MKT') if side == 'LONG' else ('LONG', 'BUY', 1, 'MKT')
        )
    else:
        assert signal is None
        assert exit_reason == ('source_stop' if kind == 'STOP' else 'source_target')


def close_at_trigger(side, kind):
    from ati_shared_sdk.common.source_execution_contract import project_atr_bracket

    state = ready()
    current = bar(14, high=107., low=93.)
    atr = deepcopy(state.atr).update(current['timestamp'], current['high'], current['low'], current['close'])
    bracket = project_atr_bracket(state.contract, side=side.lower(), average_price=100., atr=atr,
        position_id=position_id(position(side)), evaluated_at=bar(15)['timestamp'])
    current['close'] = bracket.stop_price if kind == 'STOP' else bracket.target_price
    return state, current


@pytest.mark.parametrize('split', [False, True])
def test_marketable_close_exit_runs_through_the_native_replay(monkeypatch, split):
    test_native_source_owner_reverse_costs_checkpoint_and_no_early_bracket(
        monkeypatch, split, False, False, False, close_bracket=True)


@pytest.mark.parametrize('split', [False, True])
def test_marketable_close_reversal_runs_through_native_replay(monkeypatch, split):
    test_native_source_owner_reverse_costs_checkpoint_and_no_early_bracket(
        monkeypatch, split, False, False, False, close_collision=True)


def test_history_prefix_is_not_replaced_by_score_window():
    from ati_shared_sdk.common.historical_runtime.warmup import ExecutionBars
    s=source()
    with pytest.raises(ValueError,match='origin_missing'):s.seed([bar(3)],bar(3)['timestamp'])
    s.seed(ExecutionBars([bar(14)],history_context=[bar(i) for i in range(15)]),bar(14)['timestamp'])
    assert s.atr.last_timestamp==bar(13)['timestamp']==s.signals.last_timestamp
    assert s.signals.count==14

@pytest.mark.parametrize('field,value',[('symbol','NQ'),('timeframe','1m')])
def test_actual_receipt_cannot_be_replaced_by_request_claim(field,value):
    from ati_shared_sdk.common.historical_runtime.source_execution import bind_source_execution
    c=contract();b=binding(c)
    execution=HistoricalExecutionConfig(sourceExecutionContract=c,sourceExecutionHistoryBinding=b,
        initialCash=10000,flattenAtEnd=False,commissionModel='cash_per_contract',commissionPerContract=.5,fillModel={'type':'bar_close'})
    receipt=dict(schemaVersion='source-execution-history-receipt.v1',historyOrigin=ORIGIN.isoformat(),historySourceVersionId=b.historySourceVersionId,sourceManifestHash=b.sourceManifestHash,symbol='MNQ',timeframe='5m')
    request=SimpleNamespace(execution=execution,symbols=['MNQ'],timeframe='5m')
    with pytest.raises(ValueError,match='actual_history_receipt'):
        bind_source_execution(_ReplaySession(10000,2,10000),SimpleNamespace(),request,[bar()],{},None,receipt=receipt|{field:value})


def test_source_marker_without_contract_cannot_succeed_as_empty_graph():
    from ati_shared_sdk.common.source_execution_contract import build_source_execution_ee_rule
    from ati_shared_sdk.common.historical_runtime.source_execution import bind_source_execution
    workflow=SimpleNamespace(runtime_specs=SimpleNamespace(ee_spec={'rules':[build_source_execution_ee_rule(contract())]}))
    with pytest.raises(ValueError,match='owner_required'):
        bind_source_execution(_ReplaySession(10000,2,10000),workflow,SimpleNamespace(execution=HistoricalExecutionConfig()),[],{},None)

@pytest.mark.parametrize('override',['legacy','disabled','other_hash','additional'])
def test_effective_ee_override_is_not_silently_discarded(override):
    from ati_shared_sdk.common.source_execution_contract import build_source_execution_ee_rule
    from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
    from ati_shared_sdk.common.historical_runtime.source_execution import bind_source_execution
    c=contract();b=binding(c);rule=build_source_execution_ee_rule(c)
    execution=HistoricalExecutionConfig(sourceExecutionContract=c,sourceExecutionHistoryBinding=b,
        initialCash=10000,flattenAtEnd=False,commissionModel='cash_per_contract',commissionPerContract=.5,fillModel={'type':'bar_close'})
    request=SimpleNamespace(execution=execution,symbols=['MNQ'],timeframe='5m',start_time=ORIGIN,end_time=bar(1)['timestamp'])
    workflow=SimpleNamespace(metadata={'sourceExecutionContract':c.model_dump(mode='json'),'sourceExecutionContractHash':c.contract_hash},
        runtime_specs=SimpleNamespace(ee_spec={'rules':[rule]}))
    receipt=dict(schemaVersion='source-execution-history-receipt.v1',historyOrigin=ORIGIN.isoformat(),historySourceVersionId=b.historySourceVersionId,sourceManifestHash=b.sourceManifestHash,symbol='MNQ',timeframe='5m')
    effective=dict(ruleId=rule['ruleId'],layer='state',type='sourceExecution',enabled=True,params=deepcopy(rule['triggerParams']))
    rows=[effective]
    if override=='legacy':effective.update(type='reverseSignal',params={'policy':'close_immediately'})
    if override=='disabled':effective['enabled']=False
    if override=='other_hash':effective['params']['contractHash']='0'*64
    if override=='additional':rows.append(dict(ruleId='other',layer='state',type='reverseSignal',enabled=True,params={'policy':'close_immediately'}))
    ee=ExitEngineSpec(strategyEESpec={'layers':{'state':rows}})
    with pytest.raises(ValueError,match='compiled_ee_marker'):
        bind_source_execution(_ReplaySession(10000,2,10000),workflow,request,[bar()],{},ee,receipt=receipt)


@pytest.mark.parametrize('split',[False,True])
def test_actual_native_replay_accepts_changed_version_label_not_changed_manifest(monkeypatch,split):
    from ati_shared_sdk.common.historical_runtime import source_execution
    original=source_execution.bind_source_execution
    seen=[]
    def observed(*args,receipt=None,**kwargs):
        changed={**receipt,'historySourceVersionId':'new-observation-label'}
        frozen=args[2].execution.sourceExecutionHistoryBinding.historySourceVersionId
        result=original(*args,receipt=changed,**kwargs)
        assert args[2].execution.sourceExecutionHistoryBinding.historySourceVersionId==frozen
        assert changed['historySourceVersionId']=='new-observation-label'
        seen.append(result)
        return result
    monkeypatch.setattr(source_execution,'bind_source_execution',observed)
    test_native_source_owner_reverse_costs_checkpoint_and_no_early_bracket(monkeypatch,split,False,False,False)
    assert seen


@pytest.mark.parametrize('split',[False,True])
def test_actual_native_replay_observes_fresh_manifest_without_frozen_identity_gate(monkeypatch,split):
    from ati_shared_sdk.common.historical_runtime import source_execution
    original=source_execution.bind_source_execution
    observed=[]
    def current(*args,receipt=None,**kwargs):
        changed={**receipt,'sourceManifestHash':'f'*64,'historySourceVersionId':'fresh-physical-observation'}
        prior=args[2].execution.sourceExecutionHistoryBinding.model_dump(mode='json')
        result=original(*args,receipt=changed,**kwargs)
        assert args[2].execution.sourceExecutionHistoryBinding.model_dump(mode='json')==prior
        observed.append(changed)
        return result
    monkeypatch.setattr(source_execution,'bind_source_execution',current)
    test_native_source_owner_reverse_costs_checkpoint_and_no_early_bracket(monkeypatch,split,False,'later',False)
    assert observed and all(r['sourceManifestHash']=='f'*64 for r in observed)
