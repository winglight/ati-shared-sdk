"""IB override on repository synthetic prepared owner; no private workflow/data."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import pickle
import pytest
from ati_shared_sdk.common.source_execution_contract import SourceExecutionContract, SourceExecutionHistoryBinding
from ati_shared_sdk.common.historical_runtime.source_execution import SourceExecutionState, position_id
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

@pytest.mark.parametrize('scored',[False,True])
@pytest.mark.parametrize('early_start',[False,True])
@pytest.mark.parametrize('frozen',[False,True])
@pytest.mark.parametrize('split',[False,True])
def test_actual_ib_source_reversal_checkpoint_and_window(monkeypatch, split, frozen, early_start, scored):
    # Cash prepared ingress is only a synthetic fixture. Futures binding is
    # installed at the actual native replay call; no production receipt claim.
    from test_prepared_historical_replay import fixture, run
    from ati_shared_sdk.common.historical_runtime import prepared, replay
    from ati_shared_sdk.common.source_execution_contract import build_source_execution_ee_rule
    c=contract();b=binding(c);args=fixture();states=[];trades=[]
    from ati_shared_sdk.common.source_execution_fees import freeze_source_fee_override, source_fee_per_side
    override=freeze_source_fee_override(c,'fee_profile.ibkr_default.v2');fee=source_fee_per_side(c,override)
    prices=[100+i*.1 for i in range(25)]+[100,104,104.1]
    rows=[bar(i,open=p,high=p+10,low=p-10,close=p,volume=100.,is_closed=True,symbol='MNQ',timeframe='5m') for i,p in enumerate(prices)]
    async def capture(owner,run_id,workflow,market,ee,**kwargs):
        owner.request.symbols=['MNQ'];owner.request.start_time=ORIGIN-timedelta(hours=12) if early_start else ORIGIN;owner.request.end_time=rows[-1]['timestamp']+timedelta(minutes=5)
        owner.request.execution=HistoricalExecutionConfig(sourceExecutionContract=c,sourceExecutionHistoryBinding=b,
            initialCash=10000,defaultQuantity=1,commissionModel='cash_per_contract',commissionPerContract=None,feeProfileId=override.feeProfileId,sourceExecutionFeeOverride=override,
            fillModel={'type':'bar_close'},slippageModel={'type':'fixed_ticks','ticks':0},flattenAtEnd=False)
        if scored:
            from ati_shared_sdk.common.source_scoring import SourceScoringContract
            owner.request.execution.sourceScoringContract=SourceScoringContract(
                historyBindingHash=b.binding_hash,frozenAuthorizationHash='b'*64,sourceFeeOverrideHash=override.override_hash,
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
            assert state.cash==pytest.approx(10000-fee)
            state=pickle.loads(pickle.dumps(state))
            right=SimpleNamespace(**vars(market));right.primary_bars=rows[26:]
            state=await replay.replay_history_batch(owner,run_id,workflow,right,ee,state,**kwargs)
        else:
            state=await replay.replay_history_batch(owner,run_id,workflow,market,ee,**kwargs)
        assert state.source_execution.accounting['cash']==pytest.approx(9992-3*fee)
        states.append(state);trades.extend(owner._state(run_id).trades);return state
    monkeypatch.setattr(prepared,'replay_history_batch',capture)
    with pytest.raises(ValueError,match='source_execution_conflicting_policy' if frozen else 'daily_report_position_not_flat'):
        run(args)
    if frozen:
        assert states==[] and trades==[]
        return
    assert states[0].position.side=='LONG' and states[0].position.quantity==1
    assert states[0].cash==pytest.approx(9992-3*fee) # short loss 8 + actual IB closed round trip + actual new-entry fee
    assert len(trades)==1 and trades[0].pnl==pytest.approx(-8-2*fee)
    assert trades[0].commission==pytest.approx(2*fee)
    assert states[0].position.entry_order['sourceEntryCommissionPaid']==fee
    actual=states[0].source_execution
    assert actual.contract==c and c.commissionPerContract==.5
    assert actual.accounting['sourceFeeOverrideHash']==override.override_hash
    saved_actual=actual.snapshot()
    scoring=actual.scoring.contract if actual.scoring is not None else None
    from ati_shared_sdk.common.historical_runtime.source_execution import SourceExecutionState
    assert SourceExecutionState.restore(saved_actual,c,b,scoring,fee_override=override).snapshot()==saved_actual
    with pytest.raises(ValueError):SourceExecutionState.restore(saved_actual,c,b,scoring)
    damaged=deepcopy(saved_actual);damaged['sourceFeeOverrideHash']='f'*64
    with pytest.raises(ValueError):SourceExecutionState.restore(damaged,c,b,scoring,fee_override=override)
    assert states[0].source_execution.bracket is not None
    assert states[0].source_execution.bracket.position_id==position_id(states[0].position)
    if scored:
        score=states[0].source_execution.scoring.report()
        # The short entry was in the prefix; only the scored long reversal's
        # entry intent and its two actual fills belong to window activity.
        assert score['activityCounts']=={'signals':1,'entrySignals':1,'filledOrders':2}
        assert score['baseline']['equity']==pytest.approx(9992-fee)
        assert score['netPnl']==pytest.approx(.2-2*fee)
        assert score['closedTradeAttributions'][0]['lifecyclePnl']==pytest.approx(-8-2*fee)
        assert score['closedTradeAttributions'][0]['windowPnl']==pytest.approx(-fee)
        from ati_shared_sdk.common.historical_runtime.source_execution import SourceExecutionState
        saved=states[0].source_execution.snapshot()
        for key in ('signals','entrySignals','filledOrders'):
            damaged=deepcopy(saved)
            damaged['scoring']['activityCounts'][key]+=1
            with pytest.raises(ValueError,match='activity'):
                SourceExecutionState.restore(damaged,c,b,states[0].source_execution.scoring.contract,fee_override=override)
        wrong=__import__('copy').deepcopy(saved)
        wrong['scoring']['ending']['cash']+=1
        with pytest.raises(ValueError,match='source_scoring_checkpoint_accounting_mismatch'):
            SourceExecutionState.restore(wrong,c,b,states[0].source_execution.scoring.contract,fee_override=override)

