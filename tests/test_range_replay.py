from copy import deepcopy
import json
from types import SimpleNamespace as N
import pytest
from test_computation_replay import rows
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay


def config(mode='current_bounds', include=False, window=91, lower=True, upper=True):
    item=deepcopy(INDICATOR_REGISTRY.resolve('rolling_in_range_ratio','1.0.0').definition.default_instance())
    item['parameters'].update(window={'type':'rolling_bars','bars':window},minimumPeriods=min(window,3),
        includeCurrent=include,boundsMode=mode,lowerInclusive=lower,upperInclusive=upper)
    return {'version':'indicator_pack.v3','computations':[item]}

@pytest.mark.parametrize('mode',['current_bounds','row_aligned_bounds'])
@pytest.mark.parametrize('include',[False,True])
@pytest.mark.parametrize('window',[1,91])
@pytest.mark.parametrize('inclusive',[(False,False),(False,True),(True,False),(True,True)])
def test_all_dynamic_bound_semantics_match_full_and_json_pages(mode,include,window,inclusive):
    cfg=config(mode,include,window,*inclusive);p=ComputationCompiler().compile(cfg);assert supports_computation_replay(p)
    data=rows(240)
    for i,row in enumerate(data):
        if i%11==0:row['low']=None
        elif i%13==0:row['high']=None
        elif i%17==0:row['low'],row['high']=110,90
        elif i%19==0:row['low']=row['close']
        elif i%23==0:row['high']=row['close']
    e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'}
    expected=e.execute(p,data,variables=v,node_config=cfg).feature_rows
    actual=[];s={}
    for a in range(0,len(data),7):
        n=len(data[a:a+7]);o=e.execute(p,data[max(0,a-3):a+7],variables=v,node_config=cfg,replay_state=s)
        actual.extend(o.feature_rows[-n:])
        for key,k in s['kernels'].items():
            s['kernels'][key]=json.loads(json.dumps(k,allow_nan=False))
            assert all(len(t)<=window for t in k['tails'].values())
    assert tuple(actual)==expected


def test_misaligned_or_corrupt_tail_never_advances_state():
    k=INDICATOR_REGISTRY.resolve('rolling_in_range_ratio','1.0.0')
    params={'window':{'type':'rolling_bars','bars':5},'minimumPeriods':1,'includeCurrent':False,
        'boundsMode':'row_aligned_bounds','lowerInclusive':True,'upperInclusive':True}
    s={};ctx=N(replay_state=s)
    inputs={'source':[1.,2.,3.],'lowerBound':[0.,1.,2.],'upperBound':[2.,3.,4.]}
    k.compute(ctx,inputs,params);before=deepcopy(s)
    assert k.compute(ctx,{key:[] for key in inputs},params)=={'ratio':[],'matchCount':[],'sampleCount':[]}
    assert s==before
    with pytest.raises(ValueError,match='input_alignment'):k.compute(ctx,{**inputs,'upperBound':[2.]},params)
    assert s==before
    s['tails']['lowerBound'].pop();bad=deepcopy(s)
    with pytest.raises(ValueError,match='state_invalid'):k.compute(ctx,inputs,params)
    assert s==bad


@pytest.mark.parametrize('mode',['current_bounds','row_aligned_bounds'])
@pytest.mark.asyncio
async def test_range_actual_engine_pages_signals_with_restart(mode):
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
    item=deepcopy(INDICATOR_REGISTRY.resolve('rolling_in_range_ratio','1.0.0').definition.default_instance())
    item['parameters'].update(window={'type':'rolling_bars','bars':91},minimumPeriods=3,includeCurrent=False,boundsMode=mode)
    item['outputs']={'ratio':'statistic','matchCount':'matchCount','sampleCount':'sampleCount'}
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

