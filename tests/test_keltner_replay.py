from copy import deepcopy
import json
import pytest
from test_computation_replay import rows
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import encode_replay_state, decode_replay_state
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay


def config(length=20,atr_length=14):
    item=deepcopy(INDICATOR_REGISTRY.resolve('keltner_channels','1.0.0').definition.default_instance())
    item['parameters'].update(length=length,atrLength=atr_length)
    return {'version':'indicator_pack.v3','computations':[item]}

@pytest.mark.parametrize('length,atr_length',[(1,1),(3,7),(20,14),(91,37)])
def test_original_keltner_math_and_gap_semantics_continue_exactly(length,atr_length):
    cfg=config(length,atr_length);p=ComputationCompiler().compile(cfg);assert supports_computation_replay(p)
    data=rows(350);e=ComputationExecutor();v={'symbol':'decision-other','timeframe':'5m'}
    expected=e.execute(p,data,variables=v,node_config=cfg).feature_rows;s={};actual=[]
    for a,b in [(0,120),(120,159),(159,171),(171,299),(299,350)]:
        out=e.execute(p,data[max(0,a-4):b],variables=v,node_config=cfg,replay_state=s)
        actual.extend(out.feature_rows[-(b-a):])
        s=decode_replay_state(json.loads(json.dumps(encode_replay_state(s),allow_nan=False)))
        assert s['owner'][1]=='1m' and s['owner'][3]==60
    assert tuple(actual)==expected


def test_embedded_atr_uses_same_existing_interval_contract_and_atomic_failure():
    cfg=config();p=ComputationCompiler().compile(cfg);e=ComputationExecutor();data=rows(150);v={'symbol':'TEST','timeframe':'1m'};s={}
    e.execute(p,data[:120],variables=v,node_config=cfg,replay_state=s);before=deepcopy(s)
    next(iter(s['kernels'].values()))['parameters']['length']=999;bad=deepcopy(s)
    with pytest.raises(ValueError,match='keltner_replay_state_invalid'):
        e.execute(p,data[120:],variables=v,node_config=cfg,replay_state=s)
    assert s==bad
    s=before
    changed=config();changed['computations'][0]['inputs']['timestamp']['ref']='bar.other_time'
    assert not supports_computation_replay(ComputationCompiler().compile(changed))

@pytest.mark.asyncio
async def test_real_multi_timeframe_graph_keltner_uses_daily_clock_and_restart():
    from test_ordered_mtf_signal_pages import fixture,VARIABLES,OPTIONS,Observer
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine,_extract_signal_rows
    from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
    from ati_shared_sdk.common.workflow_runtime.workflow_replay_plan import compile_workflow_replay_plan
    w,data,daily=fixture(600);raw=w.model_dump(mode='json',by_alias=True)
    cfg=config(20,14);cfg['computations'][0]['outputs']={'middle':'dailyEma','upper':'dailyUpper','lower':'dailyLower'}
    next(n for n in raw['nodes'] if n['nodeId']=='daily_ema')['config']=cfg
    w=StrategyStudioWorkflowDefinition.model_validate(raw);assert compile_workflow_replay_plan(w).pageable
    inputs={'bars':{'bars':data},'daily_bars':{'bars':daily}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    expected=next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id=='targets')
    owner=FeatureCheckpointReplay(w,'keltner');bag={};observer=Observer();signals=[]
    for a,b in [(0,303),(303,600)]:
        out=await owner.run_signal_pages(observer,w,inputs=inputs,variables=VARIABLES,primary_bars=data[a:b],
            source_identity='keltner',page_size=73,computation_replay_states=bag,**OPTIONS)
        assert out.status=='completed',out.error
        signals.extend(_extract_signal_rows(out.output))
        snapshot=json.loads(json.dumps(owner.export_state(bag)))
        owner=FeatureCheckpointReplay(w,'keltner');bag=owner.restore_state(snapshot)
    assert observer.rows==expected
    assert signals==_extract_signal_rows(full.output)
    assert bag['daily_ema']['owner'][1]=='1d' and bag['daily_ema']['owner'][3]==86400
