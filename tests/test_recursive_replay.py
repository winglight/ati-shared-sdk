from copy import deepcopy
import json, random
import pytest
from ati_shared_sdk.common.strategy_semantics.indicators import linear_regression_series,wavetrend_series
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from test_computation_replay import rows

@pytest.mark.parametrize('name',['linear_regression','wavetrend'])
@pytest.mark.parametrize('length',[2,3,17,91])
@pytest.mark.parametrize('offset',[0.,1e12])
def test_original_recurrence_exact_across_json_chunks_and_null_reset(name,length,offset):
    rng=random.Random(77);data=[None if i%113==0 else offset+(rng.random()-.5)*.01 for i in range(1200)]
    function=linear_regression_series if name=='linear_regression' else wavetrend_series
    args=(length,) if name=='linear_regression' else (length,length+3)
    expected=function(data,*args);state={};actual=[[] for _ in range(5)] if name=='linear_regression' else []
    for a in range(0,len(data),13):
        out=function(data[a:a+13],*args,state=state)
        if name=='linear_regression':
            for x,y in zip(actual,out):x.extend(y)
            assert len(state['window'])<=length
        else:actual.extend(out)
        state=json.loads(json.dumps(state,allow_nan=False));before=deepcopy(state)
        function([],*args,state=state);assert state==before
    assert (tuple(actual) if name=='linear_regression' else actual)==expected
    before=deepcopy(state)
    with pytest.raises((ValueError,TypeError)):function([object()],*args,state=state)
    assert state==before
    assert function([offset+.007],*args,state=state)==function([offset+.007],*args,state=deepcopy(before))

@pytest.mark.parametrize('name',['linear_regression','wavetrend'])
def test_executor_values_and_checkpoint_identity_are_exact(name):
    item=deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance())
    cfg={'version':'indicator_pack.v3','computations':[item]};p=ComputationCompiler().compile(cfg)
    data=rows(240);e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'}
    expected=e.execute(p,data,variables=v,node_config=cfg).feature_rows;s={};actual=[]
    for a in range(0,len(data),7):
        n=len(data[a:a+7]);o=e.execute(p,data[a:a+7],variables=v,node_config=cfg,replay_state=s);actual.extend(o.feature_rows[-n:])
        for k,val in s['kernels'].items():s['kernels'][k]=json.loads(json.dumps(val,allow_nan=False))
    assert tuple(actual)==expected
    next(iter(s['kernels'].values()))['schema']='corrupt';before=deepcopy(s)
    with pytest.raises(ValueError):e.execute(p,rows(250)[240:],variables=v,node_config=cfg,replay_state=s)
    assert s==before


@pytest.mark.parametrize('name',['linear_regression','wavetrend'])
@pytest.mark.asyncio
async def test_recursive_actual_engine_signal_json_restart(name):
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
    item['parameters'].update({'length':91} if name=='linear_regression' else {'channelLength':19,'averageLength':11})
    item['outputs'][next(iter(item['outputs']))]='statistic'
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

