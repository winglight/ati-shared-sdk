"""Opt-in native capabilities preserve prior template versions and closed clocks."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import pytest
from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template, rule_idea_template_catalog
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.execution_position_context import ExecutionPositionContextSnapshot
from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace, trace_scope, emit_trace

P = dict(symbol='QQQ',timeframe='5m',timezone='America/New_York',lookbackBars=1,threshold=0.)


def test_new_native_versions_have_matching_catalog_preview_identity_without_mutating_v1():
    params=P|dict(contextTimeframe='15m',contextLookbackBars=1,contextThreshold=0.)
    before=preview_rule_idea_template('rule.closed_higher_timeframe','1',params)
    new=preview_rule_idea_template('rule.closed_higher_timeframe','2',params)
    assert not before['nativeExecutionSupported'] and new['nativeExecutionSupported']
    assert new['template']['templateHash'] != before['template']['templateHash']
    assert preview_rule_idea_template('rule.closed_higher_timeframe','1',params)==before
    applied=preview_rule_idea_template('rule.first_applied_entry_cycle','1',P|dict(stopPoints=1.,takeProfitRR=2.))
    for result in (new,applied):
        item=next(t for t in rule_idea_template_catalog()['templates'] if t['templateId']==result['template']['templateId'] and t['version']==result['template']['version'])
        assert item['templateHash']==result['template']['templateHash']


@pytest.mark.parametrize('kind',['fall_repeat','spring_gap'])
def test_clock_engine_does_not_invent_or_collapse_dst_local_labels(kind):
    params={name:P[name] for name in ('symbol','timeframe','timezone')}
    params.update(entryTime='01:30:00' if kind=='fall_repeat' else '02:30:00',exitTime='03:00:00')
    starts=[datetime(2024,11,3,5,30,tzinfo=UTC),datetime(2024,11,3,6,30,tzinfo=UTC)] if kind=='fall_repeat' else [datetime(2024,3,10,6,55,tzinfo=UTC),datetime(2024,3,10,7,0,tzinfo=UTC)]
    bars=[dict(timestamp=t.isoformat(),symbol='QQQ',timeframe='5m',open=100.,high=101.,low=99.,close=100.,volume=100,is_closed=True) for t in starts]
    definition=preview_rule_idea_template('rule.market_clock','1',params)['definition']
    run=asyncio.run(StrategyStudioWorkflowEngine().run(StrategyStudioWorkflowDefinition.model_validate(definition),inputs={'bars':bars}))
    assert run.status=='completed'
    buys=[s for s in run.output['signals'] if s['action']=='BUY']
    assert len(buys)==(2 if kind=='fall_repeat' else 0)
    if buys: assert buys[0]['timestamp']!=buys[1]['timestamp']


def test_native_trace_is_bounded_complete_counts_and_context_isolation_are_explicit():
    a,b=NativeExecutionTrace('a',limit=2),NativeExecutionTrace('b')
    with trace_scope(a):
        for i in range(5): emit_trace('COMPUTATION',nodeId='features',computationId='x',implementation='ema',implementationVersion='1',mode='FULL_REPLAY',rowCount=7)
        with trace_scope(b): emit_trace('RISK',allowed=False)
    assert a.snapshot()['eventCount']==5 and len(a.snapshot()['events'])==2
    assert a.snapshot()['truncated'] and a.snapshot()['computationMetrics']['inputRows']['features|x|ema|1|FULL_REPLAY']==35
    assert b.snapshot()['counts']=={'RISK':1}
    view=a.snapshot();view['events'][0]['facts']['rowCount']=999
    assert a.snapshot()['events'][0]['facts']['rowCount']==7


def test_source_clock_opt_in_changes_fingerprint_and_rejects_old_checkpoint_but_preserves_old_config_identity():
    from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
    from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
    from ati_shared_sdk.common.workflow_runtime.computation_migrations import migrate_indicator_pack_v2_to_v3
    cfg={'version':'indicator_pack.v2','features':[],'derivedFeatures':{'change':'close - close[-1]'}}
    native={**cfg,'preserveSourceAvailability':True}
    old,new=ComputationCompiler().compile(cfg),ComputationCompiler().compile(native)
    assert old.fingerprint != new.fingerprint
    assert ComputationCompiler().compile(cfg|{'preserveSourceAvailability':False}).fingerprint==old.fingerprint
    assert migrate_indicator_pack_v2_to_v3(native)['preserveSourceAvailability'] is True
    start=datetime(2024,1,2,14,30,tzinfo=UTC)
    bars=[dict(symbol='QQQ',timeframe='5m',timestamp=(start+timedelta(minutes=5*i)).isoformat(),
        end=(start+timedelta(minutes=5*(i+1))).isoformat(),open=100.+i,high=101.+i,low=99.+i,close=100.+i,volume=100) for i in range(6)]
    bars[1]['availableAt']=(start+timedelta(minutes=25)).isoformat()
    bars[2]['revisionAvailableAt']=(start+timedelta(minutes=30)).isoformat()
    executor=ComputationExecutor();variables={'symbol':'QQQ','timeframe':'5m','timezone':'America/New_York'}
    whole=executor.execute(new,bars,variables=variables,node_config=native).feature_rows
    checkpoint={};actual=[]
    for a,b in [(0,2),(2,3),(3,6)]:
        part=executor.execute(new,bars[a:b],variables=variables,node_config=native,replay_state=checkpoint)
        # The shared executor intentionally returns retained context plus the
        # newly consumed rows. Consumers select by immutable global source ID.
        actual.extend(deepcopy(row) for row in part.feature_rows if row['barIndex'] >= a)
    assert list(whole)==actual
    stale={}
    executor.execute(old,bars[:2],variables=variables,node_config=cfg,replay_state=stale)
    with pytest.raises(ValueError,match='computation_replay_plan_changed'):
        executor.execute(new,bars[2:],variables=variables,node_config=native,replay_state=stale)


@pytest.mark.parametrize('state', ['flat','held','pending_entry','pending_exit','serialized','wrong_scope','wrong_clock'])
def test_shared_decision_gate_uses_typed_actual_position_and_order_snapshot_only(state):
    from ati_shared_sdk.common.execution_position_context import EXECUTION_POSITION_INPUT_KEY
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import WorkflowExecutionContext
    preview=preview_rule_idea_template('rule.first_applied_entry_cycle','1',P|dict(stopPoints=1.,takeProfitRR=2.))
    workflow=StrategyStudioWorkflowDefinition.model_validate(preview['definition'])
    node=next(n for n in workflow.nodes if n.node_id=='signal')
    timestamp='2024-01-02T14:35:00+00:00'
    row=dict(symbol='QQQ',timeframe='5m',timestamp=timestamp,end='2024-01-02T14:40:00+00:00',
        open=100.,high=102.,low=99.,close=101.,volume=100,closeChange=1.,appliedEntryReady=True)
    envelope={'type':'feature_set','data':{'latest':row,'featureRows':[row]},'artifacts':{'bars':[row]}}
    snapshot=ExecutionPositionContextSnapshot(
        'wrong' if state=='wrong_scope' else execution_feedback_workflow_hash(workflow),'QQQ','5m',
        '2024-01-02T14:30:00+00:00' if state=='wrong_clock' else timestamp,
        1. if state=='held' else 0.,'long' if state=='held' else None,
        'entry-order' if state=='pending_entry' else None,'exit-order' if state=='pending_exit' else None)
    provider={'quantity':0} if state=='serialized' else snapshot
    context=WorkflowExecutionContext(workflow=workflow,inputs={'bar':row,EXECUTION_POSITION_INPUT_KEY:provider},
        variables={'runtimeMode':'backtest','symbol':'QQQ','timeframe':'5m'})
    engine=StrategyStudioWorkflowEngine()
    call=engine._execute_signal_rule_engine(node,{'featuresByAlias':{'primary':envelope}},context)
    if state in {'serialized','wrong_scope','wrong_clock'}:
        with pytest.raises(ValueError,match='execution_position_'):
            asyncio.run(call)
    else:
        output=asyncio.run(call)
        assert bool(output['signals'])==(state=='flat')
        if state!='flat': assert output['trace']['executionGate']['blockedEntries']==1


def test_passive_trace_does_not_modify_signal_or_native_pending_order_identity():
    from ati_shared_sdk.common.historical_runtime.event_trace import trace_signal_batch
    from ati_shared_sdk.common.order_lifecycle import create_pending_entry_order
    raw={'symbol':'QQQ','timeframe':'5m','timestamp':'2024-01-02T14:35:00+00:00',
         'action':'BUY','side':'long','price':101.,'entryPrice':101.}
    original=deepcopy(raw)
    bar={'timestamp':raw['timestamp'],'timeframe':'5m','open':100.,'high':102.,'low':99.,'close':101.}
    baseline,_=create_pending_entry_order(raw,order_spec={'orderType':'MKT'},bar_index=1,timestamp=raw['timestamp'])
    with trace_scope(NativeExecutionTrace('run')):
        returned=trace_signal_batch(raw,bar,1)
        traced,_=create_pending_entry_order(returned,order_spec={'orderType':'MKT'},bar_index=1,timestamp=raw['timestamp'])
    assert returned is raw and raw==original
    assert traced.order_id==baseline.order_id and traced.signal==baseline.signal


def test_new_native_gate_and_clock_contracts_are_visible_in_shared_registry_and_static_validation():
    from ati_shared_sdk.common.workflow_runtime.semantic_capabilities import semantic_capabilities_for
    engine=StrategyStudioWorkflowEngine()
    definitions={d.node_type:d for d in engine.list_node_definitions()}
    assert definitions['feature.indicator_pack'].config_schema['properties']['preserveSourceAvailability']['type']=='boolean'
    caps=semantic_capabilities_for('decision.signal_rule_engine')
    native=next(c for c in caps if c['capabilityId']=='execution.native_position_pending_snapshot.v1')
    assert native['configSelector']=={'entryExecutionGate':'flat_no_pending.v1'}
    assert 'paper' not in native['environmentCoverage'] and 'live' not in native['environmentCoverage']
    preview=preview_rule_idea_template('rule.first_applied_entry_cycle','1',P|dict(stopPoints=1.,takeProfitRR=2.))
    bad=deepcopy(preview['definition'])
    bad['workflowConfig']['evaluationMode']='vectorized'
    issues=engine.validate(StrategyStudioWorkflowDefinition.model_validate(bad))
    assert any(i.code=='execution_position_gate_contract_invalid' for i in issues)
