from datetime import datetime,timezone
import pytest
from ati_shared_sdk.common.copilot.trade_plans import confirmed_execution_plan,plan_workflow
from ati_shared_sdk.common.copilot.compiler import compile_workflow
from ati_shared_sdk.common.schemas import StrategySpecDocument
from ati_shared_sdk.common.ee_engine import EEContext,EEPosition,EEMarketSnapshot,bind_ee_entry_references,evaluate_ee


@pytest.mark.parametrize('side',['buy','sell'])
def test_absolute_partial_targets_survive_actual_fill_restart_and_quantity_reduction(side):
    buy=side=='buy';plan=dict(symbol='QQQ',timeframe='5m',trigger='close_break',entryPrice='100',stopLossPrice='90' if buy else '110',takeProfitPrices=['110' if buy else '90','120' if buy else '80'],side=side)
    confirmed=confirmed_execution_plan(plan,stop=91 if buy else 109,targets=[111,122] if buy else [89,78],first_quantity=1,quantity=3)
    workflow=plan_workflow(confirmed,identity='fixture',armed_at=1,expires_at=3601,target_index=0,direct=True)
    spec=StrategySpecDocument.model_validate(compile_workflow(workflow)['normalizedSpec']).exit_engine_spec
    # A fill away from planned entry must not move either absolute target.
    context=EEContext(position=EEPosition(symbol='QQQ',side='long' if buy else 'short',quantity=3,entryPrice=101 if buy else 99))
    references={'copilotStop':91.0 if buy else 109.0,'copilotTarget':122.0 if buy else 78.0,'copilotPartialTarget':111.0 if buy else 89.0}
    bind_ee_entry_references(spec,context,{'referenceLevels':references})
    evaluate_ee(spec,context,EEMarketSnapshot(price=105 if buy else 95))
    context=EEContext.model_validate_json(context.model_dump_json(by_alias=True))
    decision=evaluate_ee(spec,context,EEMarketSnapshot(price=111 if buy else 89))
    assert decision.action.type=='PARTIAL_EXIT'
    assert decision.action.target_price==(111 if buy else 89)
    assert decision.action.close_percent==1/3
    context.position.quantity=2
    again=evaluate_ee(spec,context,EEMarketSnapshot(price=112 if buy else 88))
    assert again.action.type not in {'PARTIAL_EXIT','EXIT_POSITION'}
    stopped=evaluate_ee(spec,context.model_copy(deep=True),EEMarketSnapshot(price=91 if buy else 109))
    assert stopped.action.type=='EXIT_POSITION'
    final=evaluate_ee(spec,context,EEMarketSnapshot(price=122 if buy else 78))
    assert final.action.type=='EXIT_POSITION'
    assert final.action.target_price==(122 if buy else 78)


@pytest.mark.parametrize('targets,first,qty',[([110,120],None,2),([110,105],1,2),([110,120],2,2),([110,120],1,1),([99],None,2)])
def test_invalid_price_or_split_contract_is_rejected(targets,first,qty):
    plan=dict(side='buy',entryPrice='100',stopLossPrice='90',takeProfitPrices=['110','120'])
    with pytest.raises(ValueError):confirmed_execution_plan(plan,targets=targets,first_quantity=first,quantity=qty)


@pytest.mark.parametrize('split',[False,True])
def test_prepared_historical_replay_uses_same_frozen_partial_target(monkeypatch,split):
    from types import SimpleNamespace
    from ati_shared_sdk.common.historical_runtime import prepared
    from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
    from test_prepared_historical_replay import fixture,run
    args=fixture();args['execution'].update(defaultQuantity=3,commissionPerContract=.62,slippageModel={'type':'fixed_ticks','ticks':0,'tickSize':.01})
    args['workflow']['runtimeSpecs']['eeSpec']['rules']=[
      {'ruleId':'stop','layer':'risk','semantic':'hard_stop.reference_price','enabled':True,'triggerParams':{'mode':'reference_price','reference':'stop'}},
      {'ruleId':'target','layer':'profit','semantic':'take_profit.reference_price','enabled':True,'triggerParams':{'mode':'reference_price','reference':'last'}},
      {'ruleId':'partial','layer':'profit','semantic':'partial_take_profit.reference_price','enabled':True,'triggerParams':{'mode':'reference_price','reference':'first','closeQuantity':1}},
    ]
    for row in args['bars']+args['warmup_bars']:row.update(symbol='QQQ',open=100,high=100.5,low=99.5,close=100)
    args['bars'][3].update(open=111,high=112,low=110,close=111)
    args['bars'][5].update(open=122,high=123,low=121,close=122)
    first=args['bars'][0]['timestamp']
    def signals(self,workflow,bars,request,market,**kwargs):
        return [{'action':'BUY','intent':'OPEN','symbol':'QQQ','quantity':3,'entryPrice':100,'timestamp':bar['timestamp'],
                 'referenceLevels':{'stop':91,'first':111,'last':122}} if bar['timestamp'].isoformat()==first else None for bar in bars]
    monkeypatch.setattr(prepared._PreparedOwner,'_try_compute_fast_signals',signals)
    if split:
        async def replay(owner,run_id,workflow,market,ee,**kwargs):
            kwargs.pop('final_chunk',None)
            left=SimpleNamespace(**vars(market));left.primary_bars=market.primary_bars[:5]
            session=await replay_history_batch(owner,run_id,workflow,left,ee,**kwargs,total_bars=len(market.primary_bars),final_chunk=False)
            assert session.position.quantity==2
            assert session.position.ee_context.orders['entryReference:partial']==111
            right=SimpleNamespace(**vars(market));right.primary_bars=market.primary_bars[5:]
            return await replay_history_batch(owner,run_id,workflow,right,ee,session,**kwargs,total_bars=len(market.primary_bars),final_chunk=True)
        monkeypatch.setattr(prepared,'replay_history_batch',replay)
    result=run(args)
    assert sorted(trade['quantity'] for trade in result['trades'])==[1,2]
    assert {trade['exitReason'] for trade in result['trades']}=={'partial_take_profit_reference_price','take_profit'}
