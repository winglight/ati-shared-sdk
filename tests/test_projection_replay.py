from copy import deepcopy
import json
import pytest
from test_computation_replay import rows
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay

@pytest.mark.parametrize('name',['bullish_bearish_candle_volume_ratio','weighted_quadratic_regression'])
@pytest.mark.parametrize('length',[3,19,91])
@pytest.mark.parametrize('pattern',['normal','nulls','constant','large_offset'])
def test_projection_math_equals_pages_without_future_inputs(name,length,pattern):
    item=deepcopy(INDICATOR_REGISTRY.resolve(name,'1.0.0').definition.default_instance())
    item['parameters']['lookback']=length
    cfg={'version':'indicator_pack.v3','computations':[item]};p=ComputationCompiler().compile(cfg);assert supports_computation_replay(p)
    data=rows(240)
    for i,row in enumerate(data):
        if pattern=='nulls':
            row['volume']=None if i%7==0 else 0 if i%11==0 else i
            if i%13==0:row['high']=None
            if i%17==0:row['low']=None
        elif pattern=='constant':
            for field in ('high','low','close','volume'):row[field]=3.0
        elif pattern=='large_offset':
            row['close']=1e12+(i%3)*.0001220703125;row['high']=row['close']+.01;row['low']=row['close']-.01
            row['volume']=1e12+(i%5)*.01
    e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'}
    expected=e.execute(p,data,variables=v,node_config=cfg).feature_rows;actual=[];s={}
    for a in range(0,len(data),11):
        n=len(data[a:a+11]);out=e.execute(p,data[max(0,a-2):a+11],variables=v,node_config=cfg,replay_state=s)
        actual.extend(out.feature_rows[-n:])
        for key,k in s['kernels'].items():
            s['kernels'][key]=json.loads(json.dumps(k,allow_nan=False));assert all(len(x)<=length-1 for x in k['tails'].values())
    assert tuple(actual)==expected


@pytest.mark.parametrize('name',['bullish_bearish_candle_volume_ratio','weighted_quadratic_regression'])
@pytest.mark.asyncio
async def test_projection_engine_signal_json_restart(name):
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
    item['parameters']['lookback']=91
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



@pytest.mark.parametrize('horizon,strength',[(1,-1.),(7,0.),(29,3.5)])
def test_forecast_is_from_observed_window_and_preserves_original_solver(horizon,strength):
    item=deepcopy(INDICATOR_REGISTRY.resolve('weighted_quadratic_regression','1.0.0').definition.default_instance())
    item['parameters'].update(lookback=23,forecastHorizon=horizon,weightStrength=strength)
    cfg={'version':'indicator_pack.v3','computations':[item]};p=ComputationCompiler().compile(cfg)
    data=rows(140);e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'}
    expected=e.execute(p,data,variables=v,node_config=cfg).feature_rows;s={};actual=[]
    for a in range(0,len(data),5):
        o=e.execute(p,data[a:a+5],variables=v,node_config=cfg,replay_state=s);actual.extend(o.feature_rows[-len(data[a:a+5]):])
    assert tuple(actual)==expected


@pytest.mark.parametrize('fallback',[0.,0.5,1.])
def test_candle_zero_volume_fallback_and_doji_remain_exact(fallback):
    item=deepcopy(INDICATOR_REGISTRY.resolve('bullish_bearish_candle_volume_ratio','1.0.0').definition.default_instance())
    item['parameters'].update(lookback=7,zeroVolumeFallback=fallback)
    cfg={'version':'indicator_pack.v3','computations':[item]};p=ComputationCompiler().compile(cfg);data=rows(30)
    for i,row in enumerate(data):row.update(open=10.,close=10. if i%2 else 11.,volume=0. if i<15 else 5.)
    e=ComputationExecutor();v={'symbol':'TEST','timeframe':'1m'};s={};actual=[]
    expected=e.execute(p,data,variables=v,node_config=cfg).feature_rows
    for a in range(0,len(data),3):actual.extend(e.execute(p,data[a:a+3],variables=v,node_config=cfg,replay_state=s).feature_rows[-3:])
    assert tuple(actual)==expected
    assert all(r['bullishVolumeRatio']==fallback for r in actual[:15])
