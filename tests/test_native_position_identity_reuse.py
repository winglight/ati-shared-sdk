"""Single-call native identity reuse; position and mutable workflow checks remain."""
import ast
import inspect
from dataclasses import asdict, replace
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
from ati_shared_sdk.common.execution_position_context import ExecutionPositionContextSnapshot, EXECUTION_POSITION_INPUT_KEY
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime import workflow_engine as runtime


def fixture():
    machine = {'version':'feature_state_machine.v1','partitionBy':['symbol'],'orderBy':'timestamp',
        'evaluation':{'trigger':'bar_close','transitionPolicy':'first_match','assignments':'simultaneous','nullConditionPolicy':'false'},
        'executionPositionContext':'native_flat_pending.v1','machines':[], 'windows':{},
        'exports':{'flat':'executionIsFlat'}}
    nodes=[{'nodeId':'source','type':'source.market_bars','title':'source','config':{'symbol':'MNQ','timeframe':'5m'}}]
    nodes += [dict(nodeId=f'm{i}',type='feature.state_machine',title=f'm{i}',config=machine.copy()) for i in range(3)]
    w=StrategyStudioWorkflowDefinition.model_validate(dict(workflowId='identity-proof',name='Identity proof',nodes=nodes,
        edges=[dict(fromNodeId=a,toNodeId=b,toInputKey='features',fromPath='$') for a,b in [('source','m0'),('m0','m1'),('m1','m2')]],outputNodeId='m2',
        workflowConfig={'stateful':True,'evaluationMode':'stateful_bar'},executionProfile={'symbol':'MNQ','timeframe':'5m','timezone':'America/New_York'}),context={'validationScope':'workflow_patch'})
    bar={'timestamp':datetime(2026,1,5,14,30,tzinfo=UTC),'symbol':'MNQ','timeframe':'5m','open':100.,'high':101.,'low':99.,'close':100.,'volume':100,'is_closed':True}
    snapshot=ExecutionPositionContextSnapshot.from_owner(workflow_hash=execution_feedback_workflow_hash(w),symbol='MNQ',timeframe='5m',bar=bar,position=None,pending_entry=None,pending_exit=None)
    return w,bar,snapshot


async def run(engine,w,bar,snapshot,**kwargs):
    return await engine.run(w,inputs={'bar':bar,EXECUTION_POSITION_INPUT_KEY:snapshot},variables={
        'runtimeMode':'backtest','symbol':'MNQ','timeframe':'5m','__statefulIncrementalReplay__':True,
        '__executionFeedbackWorkflowHash__':'forged','_position_workflow_hash':'forged'},
        precomputed_node_outputs={'source':{'type':'feature_set','data':{'featureRows':[bar],'latest':bar}}},
        validate_workflow=False,emit_events=kwargs.pop('emit_events',False),trusted_internal_replay=kwargs.pop('trusted_internal_replay',True),**kwargs)


@pytest.mark.asyncio
async def test_native_reuses_only_within_run_and_preserves_each_node_check():
    w,bar,snapshot=fixture();engine=runtime.StrategyStudioWorkflowEngine()
    with patch.object(runtime,'execution_feedback_workflow_hash',wraps=execution_feedback_workflow_hash) as hashed:
        result=await run(engine,w,bar,snapshot)
        assert result.status=='completed',result.error
        assert hashed.call_count==1
        assert all(n.status=='completed' for n in result.node_runs)
        second=await run(engine,w,bar,snapshot)
        assert second.output==result.output
        assert hashed.call_count==2
    w.nodes[1].config['exports']['flat']='not executionIsFlat'
    stale=await run(engine,w,bar,snapshot)
    assert stale.status=='failed' and 'scope_mismatch' in stale.error
    fresh=replace(snapshot,workflow_hash=execution_feedback_workflow_hash(w))
    assert (await run(engine,w,bar,fresh)).status=='completed'


@pytest.mark.parametrize('change',[{'workflow_hash':'wrong-version'},{'symbol':'MES'},{'timeframe':'1m'},{'timestamp':'2026-01-05T14:35:00+00:00'}])
@pytest.mark.asyncio
async def test_scope_and_clock_rejected(change):
    w,bar,snapshot=fixture()
    result=await run(runtime.StrategyStudioWorkflowEngine(),w,bar,replace(snapshot,**change))
    assert result.status=='failed' and ('scope_mismatch' in result.error or 'clock_mismatch' in result.error)


@pytest.mark.asyncio
async def test_serialized_provider_rejected():
    w,bar,snapshot=fixture()
    result=await run(runtime.StrategyStudioWorkflowEngine(),w,bar,asdict(snapshot))
    assert result.status=='failed' and 'provider_unavailable' in result.error


@pytest.mark.parametrize('mode',['ordinary','events','custom_executor','custom_helper'])
@pytest.mark.asyncio
async def test_unproven_paths_keep_fresh_checks(mode):
    w,bar,snapshot=fixture();engine=runtime.StrategyStudioWorkflowEngine()
    options={}
    if mode=='ordinary': options['trusted_internal_replay']=False
    if mode=='events': options['emit_events']=True
    if mode=='custom_executor':
        original=engine._executors['feature.state_machine']
        async def wrapped(*args): return await original(*args)
        engine._executors['feature.state_machine']=wrapped
    if mode=='custom_helper':
        original=engine._extract_feature_rows
        engine._extract_feature_rows=lambda *args:original(*args)
    with patch.object(runtime,'execution_feedback_workflow_hash',wraps=execution_feedback_workflow_hash) as hashed:
        result=await run(engine,w,bar,snapshot,**options)
        assert result.status=='completed',result.error
        assert hashed.call_count==3


@pytest.mark.asyncio
async def test_mutating_custom_executor_never_gets_cached_identity():
    w,bar,snapshot=fixture();engine=runtime.StrategyStudioWorkflowEngine()
    original=engine._executors['feature.state_machine']
    async def mutate(node,inputs,context):
        output=await original(node,inputs,context)
        if node.node_id=='m0': w.metadata['changed']='within-run'
        return output
    engine._executors['feature.state_machine']=mutate
    result=await run(engine,w,bar,snapshot)
    assert result.status=='failed' and 'scope_mismatch' in result.error


def test_whitelisted_executors_do_not_suspend():
    import textwrap
    for method in runtime._POSITION_HASH_PURE_EXECUTORS.values():
        tree=ast.parse(textwrap.dedent(inspect.getsource(method)))
        assert not any(isinstance(n,(ast.Await,ast.Yield,ast.YieldFrom)) for n in ast.walk(tree))


@pytest.mark.parametrize('kind',['subclass','instance'])
@pytest.mark.asyncio
async def test_custom_trace_mutation_keeps_per_node_identity_validation(kind):
    from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace,trace_scope
    w,bar,snapshot=fixture()
    class MutatingTrace(NativeExecutionTrace):
        def record_node_performance(self,node_id,node_type,seconds):
            super().record_node_performance(node_id,node_type,seconds)
            if node_id=='m0': w.nodes[2].config['exports']['flat']='not executionIsFlat'
    trace=MutatingTrace('test')
    if kind=='instance':
        trace=NativeExecutionTrace('test')
        original=trace.record_node_performance
        def mutate(node_id,node_type,seconds):
            original(node_id,node_type,seconds)
            if node_id=='m0': w.nodes[2].config['exports']['flat']='not executionIsFlat'
        trace.record_node_performance=mutate
    with trace_scope(trace):
        result=await run(runtime.StrategyStudioWorkflowEngine(),w,bar,snapshot)
    assert result.status=='failed' and 'scope_mismatch' in result.error


@pytest.mark.asyncio
async def test_standard_passive_trace_and_unused_callbacks_keep_native_fast_path():
    from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace,trace_scope
    w,bar,snapshot=fixture()
    def forbidden(*args): raise AssertionError('unused callback invoked')
    engine=runtime.StrategyStudioWorkflowEngine(event_emitter=forbidden,run_recorder=forbidden)
    trace=NativeExecutionTrace('test')
    with trace_scope(trace),patch.object(runtime,'execution_feedback_workflow_hash',wraps=execution_feedback_workflow_hash) as hashed:
        result=await run(engine,w,bar,snapshot)
        assert result.status=='completed',result.error
        assert hashed.call_count==1
        assert sum(v['calls'] for v in trace.node_performance.values())==3


@pytest.mark.asyncio
async def test_custom_trace_emit_hook_falls_back():
    from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace,trace_scope
    w,bar,snapshot=fixture();trace=NativeExecutionTrace('test')
    original=trace.emit
    trace.emit=lambda *args,**kwargs:original(*args,**kwargs)
    with trace_scope(trace),patch.object(runtime,'execution_feedback_workflow_hash',wraps=execution_feedback_workflow_hash) as hashed:
        result=await run(runtime.StrategyStudioWorkflowEngine(),w,bar,snapshot)
        assert result.status=='completed',result.error
        assert hashed.call_count==3


@pytest.mark.asyncio
async def test_every_node_still_validates_its_owner_snapshot():
    from ati_shared_sdk.common import execution_position_context as owner
    w,bar,snapshot=fixture()
    with patch.object(owner,'require_execution_position_snapshot',wraps=owner.require_execution_position_snapshot) as validate:
        result=await run(runtime.StrategyStudioWorkflowEngine(),w,bar,snapshot)
        assert result.status=='completed',result.error
        assert validate.call_count==6  # engine boundary plus each shared machine kernel
