"""Typed native ledger context affects transitions, never inferred from signals."""
import asyncio
from copy import deepcopy
import pytest
from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template
from ati_shared_sdk.common.execution_position_context import ExecutionPositionContextSnapshot, EXECUTION_POSITION_INPUT_KEY
from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, WorkflowExecutionContext


def workflow():
    d=preview_rule_idea_template('rule.first_applied_entry_cycle','1',dict(symbol='MNQ',timeframe='5m',
        timezone='America/New_York',lookbackBars=1,threshold=0.,stopPoints=80.,takeProfitRR=.5))['definition']
    node=next(n for n in d['nodes'] if n['nodeId']=='appliedCycle')
    node['config']={'version':'feature_state_machine.v1','executionPositionContext':'native_flat_pending.v1',
        'partitionBy':['symbol'],'orderBy':'timestamp','evaluation':{'trigger':'bar_close','transitionPolicy':'first_match','assignments':'simultaneous','nullConditionPolicy':'false'},
        'machines':[{'id':'cycle','initialState':'ARMED','transitions':[
            {'id':'consume','from':'ARMED','to':'USED','when':'executionIsFlat and not executionPendingEntry and not executionPendingExit and close < open'}]}],
        'exports':{'eligible':"machine.cycle.state == 'USED'"}}
    return StrategyStudioWorkflowDefinition.model_validate(d)


@pytest.mark.parametrize('state',['flat','held','pending_entry','pending_exit','serialized','wrong_symbol','wrong_tf','wrong_clock','paper','old_rows','unclosed','row_wrong_tf'])
def test_current_native_snapshot_is_verified_and_reserved_fields_cannot_be_spoofed(state):
    w=workflow();node=next(n for n in w.nodes if n.node_id=='appliedCycle')
    stamp='2025-10-01T14:45:00+00:00'
    row=dict(symbol='MNQ',timeframe='5m',timestamp=stamp,end='2025-10-01T14:50:00+00:00',
        open=101.,high=102.,low=99.,close=100.,volume=1.,executionIsFlat=True,
        executionQuantity=0.,executionPendingEntry=False,executionPendingExit=False)
    if state=='unclosed':row['is_closed']=False
    if state=='row_wrong_tf':row['timeframe']='15m'
    snapshot=ExecutionPositionContextSnapshot(execution_feedback_workflow_hash(w),
        'MES' if state=='wrong_symbol' else 'MNQ','15m' if state=='wrong_tf' else '5m',
        '2025-10-01T14:40:00+00:00' if state=='wrong_clock' else stamp,
        1. if state=='held' else 0.,'long' if state=='held' else None,
        'pending' if state=='pending_entry' else None,'exit' if state=='pending_exit' else None)
    context=WorkflowExecutionContext(workflow=w,inputs={'bar':row,EXECUTION_POSITION_INPUT_KEY:
        {'quantity':0} if state=='serialized' else snapshot},variables={'runtimeMode':'paper' if state=='paper' else 'backtest','symbol':'MNQ','timeframe':'5m'})
    rows=[{**row,'timestamp':'2025-10-01T14:40:00+00:00'},row] if state=='old_rows' else [row]
    call=StrategyStudioWorkflowEngine()._execute_feature_state_machine(node,{'features':{'type':'feature_set','data':{'featureRows':rows,'latest':row}}},context)
    if state in {'serialized','wrong_symbol','wrong_tf','wrong_clock','paper','old_rows','unclosed','row_wrong_tf'}:
        with pytest.raises(ValueError,match='execution_position_'):asyncio.run(call)
    else:
        result=asyncio.run(call)
        assert result['data']['latest']['eligible'] is (state=='flat')
        assert result['data']['latest']['executionQuantity']==(1. if state=='held' else 0.)


def test_optional_contract_is_hashed_and_unknown_modes_rejected():
    from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config
    cfg=next(n.config for n in workflow().nodes if n.node_id=='appliedCycle')
    old=deepcopy(cfg);old.pop('executionPositionContext')
    assert compile_state_machine_config(cfg).config_hash != compile_state_machine_config(old).config_hash
    with pytest.raises(ValueError):compile_state_machine_config({**cfg,'executionPositionContext':'serialized'})


@pytest.mark.parametrize('stamp,clock', [('2025-03-09T06:55:00+00:00','03:00:00'),('2025-11-02T05:55:00+00:00','01:00:00'),('2025-11-02T06:55:00+00:00','02:00:00')])
def test_provider_clock_uses_real_elapsed_bar_end_across_missing_and_repeated_dst_hours(stamp,clock):
    from ati_shared_sdk.common.execution_position_context import execution_position_feature_row
    snapshot=ExecutionPositionContextSnapshot('workflow','MES','5m',stamp,0.,None,None,None)
    row=execution_position_feature_row(snapshot,timezone='America/New_York')
    assert row['executionBarCloseTime']==clock
    assert row['executionBarEndEpoch']-row['executionTimestampEpoch']==300


def test_direct_prepared_scan_cannot_silently_treat_missing_provider_as_false_or_trust_serialized_rows():
    from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine
    cfg=next(n.config for n in workflow().nodes if n.node_id=='appliedCycle')
    row=dict(symbol='MNQ',timeframe='5m',timestamp='2025-10-01T14:45:00Z',open=101.,high=102.,low=99.,close=100.,volume=1.,
        executionIsFlat=True,executionPendingEntry=False,executionPendingExit=False)
    for provider in (None,{'quantity':0.}):
        with pytest.raises(ValueError,match='execution_position_provider_unavailable'):
            scan_state_machine([row],cfg,execution_position_context=provider)
