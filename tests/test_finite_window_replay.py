from copy import deepcopy
import json
import pytest
from test_computation_replay import rows
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay

@pytest.mark.parametrize('name',['rolling_mean','rolling_median','rolling_quantile','rolling_percentile_rank','rolling_stddev','rolling_zscore'])
@pytest.mark.parametrize('include',[True,False])
@pytest.mark.parametrize('window',[1,91])
def test_original_full_statistic_equals_pages_and_json_restart(name,include,window):
    item=deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance())
    item['parameters'].update(window={'type':'rolling_bars','bars':window},minimumPeriods=min(3,window),includeCurrent=include)
    cfg={'version':'indicator_pack.v3','computations':[item]}
    plan=ComputationCompiler().compile(cfg);assert supports_computation_replay(plan)
    data=rows(240);executor=ComputationExecutor();variables={'symbol':'TEST','timeframe':'1m'}
    expected=executor.execute(plan,data,variables=variables,node_config=cfg).feature_rows
    state={};actual=[]
    for a in range(0,len(data),17):
        b=min(a+17,len(data))
        output=executor.execute(plan,data[max(0,a-4):b],variables=variables,node_config=cfg,replay_state=state)
        actual.extend(output.feature_rows[-(b-a):])
        # The official replay encoder handles clocks; raw kernel state is JSON.
        for key,kernel in state['kernels'].items():
            state['kernels'][key]=json.loads(json.dumps(kernel))
            assert len(kernel['tail'])<=window
    assert tuple(actual)==expected


def test_corrupt_kernel_suffix_fails_without_modifying_computation_state():
    item=deepcopy(INDICATOR_REGISTRY.resolve('rolling_mean','1.0.0').definition.default_instance())
    cfg={'version':'indicator_pack.v3','computations':[item]};p=ComputationCompiler().compile(cfg)
    e=ComputationExecutor();s={};data=rows(40);v={'symbol':'TEST','timeframe':'1m'}
    e.execute(p,data[:23],variables=v,node_config=cfg,replay_state=s)
    next(iter(s['kernels'].values()))['tail'].pop()
    before=deepcopy(s)
    with pytest.raises(ValueError,match='finite_window_replay_state_invalid'):
        e.execute(p,data[23:],variables=v,node_config=cfg,replay_state=s)
    assert s==before


@pytest.mark.parametrize('name',['rolling_mean','rolling_median','rolling_quantile','rolling_percentile_rank','rolling_stddev','rolling_zscore'])
@pytest.mark.asyncio
async def test_actual_engine_generic_plan_pages_statistic_signals_with_restart(name):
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
    item['parameters'].update(window={'type':'rolling_bars','bars':91},minimumPeriods=3,includeCurrent=False)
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


@pytest.mark.parametrize('name',['rolling_stddev','rolling_zscore'])
@pytest.mark.parametrize('include',[True,False])
@pytest.mark.parametrize('values',[
    [None]*80,
    [3.0]*80,
    [1e12+(i%3)*0.0001220703125 for i in range(80)],
    [None if i%7==0 else (-1 if i%2 else 1)*1e150 for i in range(80)],
])
def test_moment_tail_keeps_exact_null_zero_variance_and_cancellation_math(name,include,values):
    item=deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance())
    item['parameters'].update(window={'type':'rolling_bars','bars':19},minimumPeriods=2,includeCurrent=include)
    cfg={'version':'indicator_pack.v3','computations':[item]};plan=ComputationCompiler().compile(cfg)
    data=rows(len(values))
    for row,value in zip(data,values):row['close']=value
    e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'}
    expected=e.execute(plan,data,variables=v,node_config=cfg).feature_rows
    actual=[];state={}
    for a in range(0,len(data),3):
        out=e.execute(plan,data[a:a+3],variables=v,node_config=cfg,replay_state=state)
        actual.extend(out.feature_rows[-len(data[a:a+3]):])
        for key,value in state['kernels'].items():state['kernels'][key]=json.loads(json.dumps(value,allow_nan=False))
    assert tuple(actual)==expected
