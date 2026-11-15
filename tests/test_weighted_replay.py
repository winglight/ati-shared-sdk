from copy import deepcopy
import json
import random
import pytest
from ati_shared_sdk.common.strategy_semantics.indicators import wma_series, hma_series
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from test_computation_replay import rows

@pytest.mark.parametrize('function',[wma_series,hma_series])
@pytest.mark.parametrize('period',[1,2,17,91])
def test_recursive_weighted_operations_exact_across_chunks_and_json(function,period):
    rng=random.Random(91)
    values=[None if i%83==0 else 1e12+rng.random()*.01 for i in range(1000)]
    expected=function(values,period);actual=[];state={}
    for a in range(0,len(values),13):
        actual.extend(function(values[a:a+13],period,state=state))
        state=json.loads(json.dumps(state,allow_nan=False))
        before=deepcopy(state);assert function([],period,state=state)==[];assert state==before
        if state:
            parts=[state] if function is wma_series else [state[k] for k in ('half','full','difference')]
            assert all(len(p['window'])<=p['period'] for p in parts)
    assert actual==expected

@pytest.mark.parametrize('name',['wma','hma'])
def test_computation_owner_keeps_exact_values_and_rolls_back_bad_state(name):
    item=deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance())
    item['parameters']['length']=29;cfg={'version':'indicator_pack.v3','computations':[item]}
    plan=ComputationCompiler().compile(cfg);data=rows(240);e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'}
    expected=e.execute(plan,data,variables=v,node_config=cfg).feature_rows;actual=[];state={}
    for a in range(0,len(data),11):
        n=len(data[a:a+11]);r=e.execute(plan,data[a:a+11],variables=v,node_config=cfg,replay_state=state)
        actual.extend(r.feature_rows[-n:])
        for key,k in state['kernels'].items():state['kernels'][key]=json.loads(json.dumps(k))
    assert tuple(actual)==expected
    kernel=next(iter(state['kernels'].values()))
    target=kernel if name=='wma' else kernel['full'];target['period']=777
    before=deepcopy(state)
    newer=rows(250)[240:]
    with pytest.raises(ValueError):e.execute(plan,newer,variables=v,node_config=cfg,replay_state=state)
    assert state==before


@pytest.mark.parametrize('name',['wma','hma'])
@pytest.mark.asyncio
async def test_weighted_actual_engine_pages_exact_signals_with_restart(name):
    from test_ordered_mtf_signal_pages import fixture, VARIABLES, OPTIONS
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, _extract_signal_rows
    from ati_shared_sdk.common.workflow_runtime.workflow_replay_plan import compile_workflow_replay_plan
    from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
    w,data,_=fixture(240);raw=w.model_dump(mode='json',by_alias=True)
    keep={'bars','boundary','decision','output'}
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in keep]
    raw['edges']=[e for e in raw['edges'] if e['fromNodeId'] in keep and e['toNodeId'] in keep]
    raw['edges'].append({'fromNodeId':'boundary','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'})
    item=deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance())
    item['parameters']['length']=91
    item['outputs']={'value':'statistic'}
    next(n for n in raw['nodes'] if n['nodeId']=='boundary')['config']={'version':'indicator_pack.v3','computations':[item]}
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':'gt',
        'left':{'type':'feature','ref':'close'},'right':{'type':'feature','ref':'statistic'}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw)
    plan=compile_workflow_replay_plan(w);assert plan.pageable and plan.signal_output_supported
    inputs={'bars':{'bars':data}};engine=StrategyStudioWorkflowEngine()
    full=await engine.run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    owner=FeatureCheckpointReplay(w,'finite');bag={};actual=[]
    for a,b in [(0,113),(113,240)]:
        out=await owner.run_signal_pages(engine,w,inputs=inputs,variables=VARIABLES,primary_bars=data[a:b],
            source_identity='finite',page_size=17,computation_replay_states=bag,**OPTIONS)
        assert out.status=='completed',out.error
        actual.extend(_extract_signal_rows(out.output))
        saved=json.loads(json.dumps(owner.export_state(bag)))
        owner=FeatureCheckpointReplay(w,'finite');bag=owner.restore_state(saved)
    assert actual==_extract_signal_rows(full.output)
    assert any(row.get('signal') for row in actual) or actual

