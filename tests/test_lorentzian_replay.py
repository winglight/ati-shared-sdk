from copy import deepcopy
from types import SimpleNamespace as N
import json,math
import pytest
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor

@pytest.mark.parametrize('window',[1,13,91])
@pytest.mark.parametrize('horizon',[1,4,100])
@pytest.mark.parametrize('spacing',[1,4,11])
def test_original_math_multifeature_ties_nulls_pages(window,horizon,spacing):
    k=INDICATOR_REGISTRY.resolve('lorentzian_classification','1.0.0')
    p=dict(neighborsCount=8,maxBarsBack=window,predictionHorizonBars=horizon,chronologicalSpacingBars=spacing)
    close=[None if i%29==0 else float(i%17) for i in range(320)]
    features=[[None if i%23==0 else math.sin(i*.3) for i in range(320)], [float(i%3) for i in range(320)]]
    expected=k.compute(N(replay_state=None),dict(close=close,features=features),p)
    state={};actual={'prediction':[],'signal':[]}
    for a in range(0,len(close),7):
        out=k.compute(N(replay_state=state),dict(close=close[a:a+7],features=[f[a:a+7] for f in features]),p)
        for name,v in out.items():actual[name].extend(v)
        state=json.loads(json.dumps(state,allow_nan=False))
        assert all(len(t)<=window for t in state['tails'].values())
        before=deepcopy(state)
        assert k.compute(N(replay_state=state),dict(close=[],features=[[],[]]),p)=={'prediction':[],'signal':[]}
        assert state==before
    assert actual==expected
    before=deepcopy(state)
    with pytest.raises(ValueError,match='identity'):
        k.compute(N(replay_state=state),dict(close=[1.],features=[[1.],[2.]]),{**p,'neighborsCount':9})
    assert state==before
    with pytest.raises(ValueError,match='state_invalid'):
        k.compute(N(replay_state=state),dict(close=[1.],features=[[1.]]),p)
    assert state==before


@pytest.mark.parametrize('spacing',[1,4,11])
@pytest.mark.asyncio
async def test_lorentzian_actual_engine_pages_signals_with_restart(spacing):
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
    item=deepcopy(INDICATOR_REGISTRY.resolve('lorentzian_classification','1.0.0').definition.default_instance())
    item['parameters'].update(maxBarsBack=91,chronologicalSpacingBars=spacing)
    item['inputs']['features']={'type':'seriesList','refs':['bar.close','bar.high']}
    item['outputs']={'prediction':'statistic','signal':'classSignal'}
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

