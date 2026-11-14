from copy import deepcopy
from datetime import datetime,timedelta,timezone
import pytest
from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config,scan_state_machine
CONFIG={'version':'feature_state_machine.registered.v1','programRef':{'name':'liquidity_level_lifecycle','version':'1.0.0'},'parameters':{}}
def bars(n=10):
    return [dict(symbol='TEST',timeframe='5m',timestamp=(datetime(2020,1,1,tzinfo=timezone.utc)+timedelta(minutes=5*i)).isoformat(),open=100.,high=101.+i%4,low=99.-i%3,close=100.,volume=1.,atr=1.,is_closed=True,levelEvents=[]) for i in range(n)]

def test_restore_atomicity_and_cross_before_expiry():
    rows=bars();rows[0]['levelEvents']=[dict(level=103.,originBarIndex=0,side=1,sourceClass=0,kind='swing')]
    full=scan_state_machine(rows,CONFIG);a=scan_state_machine(rows[:3],CONFIG);saved=deepcopy(a.checkpoints)
    b=scan_state_machine(rows[3:],CONFIG,checkpoints=a.checkpoints)
    assert a.feature_rows+b.feature_rows==full.feature_rows
    assert b.checkpoints==full.checkpoints and a.checkpoints==saved
    bad=deepcopy(rows[3:]);bad[-1]['atr']='bad'
    with pytest.raises(ValueError):scan_state_machine(bad,CONFIG,checkpoints=a.checkpoints)
    assert a.checkpoints==saved
    with pytest.raises(ValueError):scan_state_machine(rows[:1],CONFIG,checkpoints=a.checkpoints)

@pytest.mark.parametrize('patch',[{'machines':[]},{'version':'bad'},{'programRef':{'name':'liquidity_level_lifecycle','version':'latest'}},{'outputs':{'liquidityValue':'close'}},{'outputs':{'liquidityValue':'liquidityLevels'}},{'parameters':{'maxAgeBars':-1}}])
def test_invalid_config(patch):
    with pytest.raises(ValueError):compile_state_machine_config({**CONFIG,**patch})

@pytest.mark.asyncio
async def test_real_engine_node_checkpoint_restore():
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    engine=StrategyStudioWorkflowEngine();rows=bars()
    def envelope(part):return {'type':'feature_set','data':{'featureRows':part,'latest':part[-1],'rows':len(part)},'artifacts':{'bars':part}}
    full=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':envelope(rows)},runtime_mode='backtest')
    assert full.status=='completed',full.error
    first=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':envelope(rows[:5])},runtime_mode='backtest')
    assert first.status=='completed',first.error
    cp=first.output['artifacts']['stateMachineCheckpoints']
    second=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':envelope(rows[5:])},runtime_mode='backtest',variables={'stateMachineCheckpoints':{'debug-node':cp}})
    assert second.status=='completed',second.error
    assert first.output['data']['featureRows']+second.output['data']['featureRows']==full.output['data']['featureRows']
    assert second.output['artifacts']['stateMachineCheckpoints']==full.output['artifacts']['stateMachineCheckpoints']

@pytest.mark.asyncio
async def test_rolling_live_owner_filters_consumed_and_retains_context():
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    engine=StrategyStudioWorkflowEngine();rows=bars(8)
    def env(rs):return {'type':'feature_set','data':{'featureRows':rs,'latest':rs[-1],'rows':len(rs)},'artifacts':{'bars':rs}}
    a=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':env(rows[:5])},runtime_mode='live')
    assert a.status=='completed',a.error
    cp=a.output['artifacts']['stateMachineCheckpoints'];previous=a.output['data']['latest']
    vars={'__statefulIncrementalReplay__':True,'stateMachineCheckpoints':{'debug-node':cp},'stateMachinePreviousRows':{'debug-node':previous}}
    b=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':env(rows)},runtime_mode='live',variables=vars)
    assert b.status=='completed',b.error
    assert b.output['stats']['processedRows']==3 and b.output['meta']['incrementalReplayContextRows']==1
    full=scan_state_machine(rows,CONFIG)
    assert b.output['artifacts']['stateMachineCheckpoints']==full.checkpoints
    vars['stateMachineCheckpoints']['debug-node']=b.output['artifacts']['stateMachineCheckpoints']
    vars['stateMachinePreviousRows']['debug-node']=b.output['data']['latest']
    unchanged=deepcopy(vars)
    repeat=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':env(rows)},runtime_mode='live',variables=vars)
    assert repeat.status=='completed',repeat.error
    assert repeat.output['stats']['processedRows']==0 and vars==unchanged
    past=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':env(rows[:-1])},runtime_mode='live',variables=vars)
    assert past.status=='failed' and 'checkpoint cursor' in past.error
    empty=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':{'type':'feature_set','data':{'featureRows':[]}}},runtime_mode='live',variables=vars)
    assert empty.status=='failed'
    mixed=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':env([*rows,{**rows[-1],'symbol':'OTHER'}])},runtime_mode='live',variables=vars)
    assert mixed.status=='failed' and 'partition' in mixed.error
    vars['stateMachineCheckpoints']['debug-node']['TEST|5m']['programRef']['version']='bad'
    bad=await engine.debug_node(node_type='feature.state_machine',config=CONFIG,resolved_inputs={'features':env(rows)},runtime_mode='live',variables=vars)
    assert bad.status=='failed'

@pytest.mark.asyncio
async def test_registered_native_warmup_then_scoring_matches_full_scan():
    from ati_shared_sdk.common.historical_runtime.stateful_warmup import prime_state_machine_features
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    # A native precomputed boundary fixture exercises the existing owner API;
    # it is not a market source admission assertion.
    w=StrategyStudioWorkflowDefinition.model_validate({'workflowId':'warm-registered','name':'Warm registered',
      'nodes':[{'nodeId':'prefix','type':'feature.indicator_pack','title':'Prefix'},
               {'nodeId':'pool','type':'feature.state_machine','title':'Pool','config':CONFIG}],
      'edges':[{'fromNodeId':'prefix','toNodeId':'pool','toInputKey':'features','fromPath':'$'}],
      'outputNodeId':'pool'})
    data=bars(8);data[0]['levelEvents']=[dict(level=103.,originBarIndex=0,side=1,sourceClass=3,kind='prior')]
    envelope={'data':{'featureRows':data,'latest':data[-1],'rows':len(data)},'artifacts':{'bars':data}}
    warm=await prime_state_machine_features(StrategyStudioWorkflowEngine(),w,
        precomputed_node_outputs={'prefix':envelope},before=data[4]['timestamp'],variables={'runtimeMode':'backtest'})
    assert 'pool' in warm.checkpoints
    def page(rs):return {'data':{'featureRows':rs,'latest':rs[-1],'rows':len(rs)},'artifacts':{'bars':rs}}
    first=await prime_state_machine_features(StrategyStudioWorkflowEngine(),w,precomputed_node_outputs={'prefix':page(data[:2])},before=data[4]['timestamp'],variables={'runtimeMode':'backtest'})
    continued=await prime_state_machine_features(StrategyStudioWorkflowEngine(),w,precomputed_node_outputs={'prefix':page(data[2:4])},before=data[4]['timestamp'],variables={'runtimeMode':'backtest'},initial_state=first)
    assert continued.checkpoints==warm.checkpoints and continued.previous_rows==warm.previous_rows
    assert compile_state_machine_config(CONFIG).requires_unbounded_history is False
    import json
    cp=json.loads(json.dumps(warm.checkpoints['pool']))
    score=scan_state_machine(data[4:],CONFIG,checkpoints=cp)
    full=scan_state_machine(data,CONFIG)
    assert score.checkpoints==full.checkpoints
    assert score.feature_rows==full.feature_rows[4:]

def test_typed_event_lists_reject_bad_shapes_but_keep_null_levels():
    from ati_shared_sdk.common.workflow_runtime.computation_executor import _validate_kernel_port_values
    def check(value):_validate_kernel_port_values([value],data_type='series<liquidityLevelEvents.v1>',nullable=False,implementation='test',port='events')
    event=dict(level=None,originBarIndex=0,side=1,sourceClass=0,kind='null evidence')
    check([event]);check([])
    for patch in ({'side':True},{'side':0},{'originBarIndex':-1},{'level':float('nan')},{'extra':1},{'sourceClass':'1'}):
        with pytest.raises(RuntimeError):check([{**event,**patch}])
    with pytest.raises(RuntimeError):check({})
    with pytest.raises(RuntimeError):_validate_kernel_port_values([1],data_type='series<boolean>',nullable=False,implementation='test',port='flag')
