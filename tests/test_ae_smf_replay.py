from copy import deepcopy
from datetime import UTC,datetime,timedelta
import json,math
import pytest
from ati_shared_sdk.common.strategy_semantics.ae_smf import evaluate_ae_smf_liquidity_sweep
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import encode_replay_state,decode_replay_state

@pytest.mark.parametrize('piv',[1,4,10])
@pytest.mark.parametrize('remove',[False,True])
def test_exact_ae_smf_bounded_state_and_json(piv,remove):
    origin=datetime(2026,1,1,tzinfo=UTC);data=[]
    for i in range(600):
        c=100+math.sin(i*.31)*4+math.sin(i*.07)*2
        data.append(dict(timestamp=(origin+timedelta(minutes=i)).isoformat(),open=c-.1,high=c+1,low=c-1,close=c,symbol='T'))
    for i in range(47,len(data),47):data[i]['close']=None
    cfg={'features':[{'type':'pivot_high_low','params':{'pivLen':piv}},
         {'type':'confirmed_pivot_pools','params':{'maxPools':7,'removeTakenPools':remove}}]}
    signals={'rules':[{'signal':'long','all':['barIndex < 0']}]}
    expected=evaluate_ae_smf_liquidity_sweep(data,cfg,signals,symbol='T');actual=[];state={}
    for a in range(0,len(data),17):
        out=evaluate_ae_smf_liquidity_sweep(data[a:a+17],cfg,signals,symbol='T',state=state,interval_seconds=60)
        actual.extend(out.feature_rows)
        state=decode_replay_state(json.loads(json.dumps(encode_replay_state(state))))
        assert len(state['rows'])<=2*piv and len(state['buy'])<=7 and len(state['sell'])<=7
    assert actual==expected.feature_rows
    before=deepcopy(state)
    assert not evaluate_ae_smf_liquidity_sweep([],cfg,signals,symbol='T',state=state,interval_seconds=60).feature_rows
    assert state==before
    with pytest.raises(ValueError,match='identity'):
        evaluate_ae_smf_liquidity_sweep(data[:1],cfg,signals,symbol='OTHER',state=state,interval_seconds=60)
    assert state==before

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
@pytest.mark.parametrize('end',[240,600])
@pytest.mark.asyncio
async def test_shared_ae_smf_actual_engine_pages_signals_with_restart(end):
    from test_ordered_mtf_signal_pages import fixture, VARIABLES, OPTIONS
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, _extract_signal_rows
    from ati_shared_sdk.common.workflow_runtime.workflow_replay_plan import compile_workflow_replay_plan
    from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
    w,data,_=fixture(end);raw=w.model_dump(mode='json',by_alias=True)
    keep={'bars','boundary','decision','output'}
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in keep]
    raw['edges']=[e for e in raw['edges'] if e['fromNodeId'] in keep and e['toNodeId'] in keep]
    raw['edges'].append({'fromNodeId':'boundary','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'})
    names=['pivot_high_low','confirmed_pivot_pools','liquidity_sweep',
           'online_draw_on_liquidity_feature_set','ucb_threshold_by_trend_strength_regime']
    computations=[deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance()) for name in names]
    next(n for n in raw['nodes'] if n['nodeId']=='boundary')['config']={'version':'indicator_pack.v3','computations':computations}
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':'gt',
        'left':{'type':'feature','ref':'close'},'right':{'type':'feature','ref':'ucbThreshold'}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw)
    plan=compile_workflow_replay_plan(w);assert plan.pageable and plan.signal_output_supported
    inputs={'bars':{'bars':data}};engine=StrategyStudioWorkflowEngine()
    full=await engine.run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    owner=FeatureCheckpointReplay(w,'finite');bag={};actual=[]
    for a,b in [(0,113),(113,end)]:
        out=await owner.run_signal_pages(engine,w,inputs=inputs,variables=VARIABLES,primary_bars=data[a:b],
            source_identity='finite',page_size=17,computation_replay_states=bag,**OPTIONS)
        assert out.status=='completed',out.error
        actual.extend(_extract_signal_rows(out.output))
        saved=json.loads(json.dumps(owner.export_state(bag)))
        owner=FeatureCheckpointReplay(w,'finite');bag=owner.restore_state(saved)
    assert actual==_extract_signal_rows(full.output)
    assert any(row.get('signal') for row in actual) or actual


@pytest.mark.parametrize('damage',['count','tail','ema','atr','pool','decays'])
def test_bad_checkpoint_and_retry_do_not_mutate_caller(damage):
    origin=datetime(2026,1,1,tzinfo=UTC)
    data=[dict(timestamp=(origin+timedelta(minutes=i)).isoformat(),high=101.,low=99.,close=100.) for i in range(100)]
    cfg={};signals={};state={}
    evaluate_ae_smf_liquidity_sweep(data[:50],cfg,signals,state=state,interval_seconds=60)
    original=deepcopy(state)
    if damage=='count':state['count']=True
    if damage=='tail':state['rows'].pop()
    if damage=='ema':state['emas']['21']['current']='bad'
    if damage=='atr':state['atr']['seed']=[0.]*14
    if damage=='pool':state['buy']=[dict(price=100.,barIndex=100000,timestamp=data[0]['timestamp'])]
    if damage=='decays':state['decays'][0]=float('inf')
    corrupt=deepcopy(state)
    with pytest.raises(ValueError,match='state_invalid'):
        evaluate_ae_smf_liquidity_sweep(data[50:],cfg,signals,state=state,interval_seconds=60)
    assert state==corrupt
    with pytest.raises(ValueError,match='source_order'):
        evaluate_ae_smf_liquidity_sweep(data[:1],cfg,signals,state=original,interval_seconds=60)
    assert original['count']==50
    got=evaluate_ae_smf_liquidity_sweep(data[50:],cfg,signals,state=original,interval_seconds=60)
    assert got.feature_rows==evaluate_ae_smf_liquidity_sweep(data,cfg,signals).feature_rows[50:]
