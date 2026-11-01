"""Real BBE74 frozen graph: unused fill columns must not reset market history."""
import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.historical_runtime.stateful_warmup import (
    _market_only_feedback_projection, _warmup_plan, prime_state_machine_features,
)


def workflow():
    return StrategyStudioWorkflowDefinition.model_validate(json.loads(
        (Path(__file__).parent / 'fixtures/bbe74_market_feedback_warmup.json').read_text()))


def test_real_graph_proof_and_original_untouched():
    w = workflow(); before = w.model_dump()
    assert _warmup_plan(w, {'frame'})[4] == set()
    projections = {}
    p = _market_only_feedback_projection(w, projections)
    assert _warmup_plan(p, {'frame'} | set(projections))[4] == {'overnight'}
    assert w.model_dump() == before
    assert next(e for e in w.edges if e.to_node_id == 'overnight').from_node_id == 'merge'


@pytest.mark.parametrize('mutation', ['fill', 'position', 'renamed', 'dynamic', 'conditional'])
def test_real_feedback_dependencies_never_primed(mutation):
    w = workflow(); machine = next(n for n in w.nodes if n.node_id == 'overnight')
    if mutation == 'fill': machine.config['exports']['fillCount'] = 'entryFillSequence'
    elif mutation == 'position': machine.config['executionPositionContext'] = {'enabled': True}
    elif mutation == 'renamed': next(n for n in w.nodes if n.node_id == 'merge').config['inputs'][1]['select'][0]['as'] = 'close'
    elif mutation == 'dynamic': machine.config['exports']['value'] = "features['entryFillSequence']"
    else: next(e for e in w.edges if e.to_node_id == 'overnight').when = {'expression': 'true'}
    assert _market_only_feedback_projection(w) is w


@pytest.mark.asyncio
async def test_real_60_session_state_warmed_causally_without_orders():
    w = workflow(); engine = StrategyStudioWorkflowEngine()
    machine = next(n for n in w.nodes if n.node_id == 'overnight')
    dates = sorted(set(machine.config['parameters']['previousFullDates'].values()))
    dates = [d for d in dates if '2025-06-01' <= d < '2025-10-01']
    rows = []; prior = 10000.
    for day_index, day in enumerate(dates):
        opened = prior * (1 + ((day_index % 7) - 3) * 0.001)
        start = datetime.fromisoformat(day + 'T09:30:00').replace(tzinfo=ZoneInfo('America/New_York'))
        for bar in range(78):
            price = opened + bar * .01
            rows.append({'symbol':'MNQ','timeframe':'5m','timestamp':(start+timedelta(minutes=5*bar)).isoformat(),
                         'open':price,'high':price+1,'low':price-1,'close':price+.01,'volume':100,'is_closed':True})
        prior = price+.01
    before = datetime.fromisoformat('2025-10-01T00:00:00-04:00')
    frame = {'type':'feature_set','data':{'featureRows':rows,'latest':rows[-1],'rows':len(rows)}}
    canonical = await engine.debug_node(node_type=machine.type, config=machine.config, resolved_inputs={'features':frame})
    assert canonical.status == 'completed', canonical.error
    frozen = w.model_dump()
    result = await prime_state_machine_features(engine,w,precomputed_node_outputs={'frame':frame},before=before)
    assert result.unprimed_nodes == []
    assert result.checkpoints['overnight'] == canonical.output['artifacts']['stateMachineCheckpoints']
    last = result.previous_rows['overnight']
    assert last['laggedObservationCount'] >= 40
    assert last['laggedSampleStd'] is not None
    assert result.diagnostics()['prefixNodes'][0]['rowCount'] == len(rows)
    assert w.model_dump() == frozen
    assert set(result.checkpoints) == {'overnight'}  # no decision, fill or order replay


def test_projection_cannot_hide_feedback_market_ancestry():
    w = workflow()
    w.edges.append(w.edges[-1].model_copy(update={'from_node_id':'fills','to_node_id':'frame'}))
    assert _market_only_feedback_projection(w) is w


@pytest.mark.asyncio
async def test_exact_selected_columns_and_independent_feedback_consumer():
    from ati_shared_sdk.common.workflow_runtime.row_merge import compile_row_merge_config, merge_row_aligned_features
    w = workflow(); machine = next(n for n in w.nodes if n.node_id == 'overnight')
    machine.config['exports']['testScope'] = 'barCount'
    other = machine.model_copy(deep=True); other.node_id = 'feedback_machine'
    other.config['exports']['fillRead'] = 'entryFillSequence'
    w.nodes.append(other)
    incoming = next(e for e in w.edges if e.to_node_id == 'overnight')
    w.edges.append(incoming.model_copy(update={'to_node_id':'feedback_machine'}))
    row = dict(symbol='MNQ',timestamp='2025-09-30T09:30:00-04:00',timeframe='5m',open=100,close=101,high=102,low=99,volume=1,is_closed=True,barCount=777,unselectedField=888)
    merge = next(n for n in w.nodes if n.node_id == 'merge')
    merged = merge_row_aligned_features({'market':[row],'fills':[dict(symbol=row['symbol'],timestamp=row['timestamp'],entryFillRefs=[],entryFillSequence=0)]},plan=compile_row_merge_config(merge.config))
    engine = StrategyStudioWorkflowEngine()
    canonical = await engine.debug_node(node_type=machine.type,config=machine.config,resolved_inputs={'features':{'type':'feature_set','data':{'featureRows':merged}}})
    assert canonical.status == 'completed'
    frozen = w.model_dump()
    result = await prime_state_machine_features(engine,w,precomputed_node_outputs={'frame':{'type':'feature_set','data':{'featureRows':[row]}}},before='2025-10-01T00:00:00-04:00')
    assert result.unprimed_nodes == ['feedback_machine']
    assert result.checkpoints['overnight'] == canonical.output['artifacts']['stateMachineCheckpoints']
    assert result.previous_rows['overnight']['testScope'] == 1
    assert 'unselectedField' not in result.previous_rows['overnight']
    assert w.model_dump() == frozen


def test_feedback_clock_projection_is_not_market_only():
    w = workflow()
    merge = next(n for n in w.nodes if n.node_id == 'merge')
    merge.config['inputs'][0]['select'] = [s for s in merge.config['inputs'][0]['select'] if s['field'] != 'timeframe']
    merge.config['inputs'][1]['select'].append({'field':'timeframe'})
    assert _market_only_feedback_projection(w) is w


@pytest.mark.asyncio
async def test_feedback_read_downstream_of_projected_market_machine_is_not_primed():
    w = workflow()
    machine = next(n for n in w.nodes if n.node_id == 'overnight')
    downstream = machine.model_copy(deep=True)
    downstream.node_id = 'fill_consumer'
    downstream.config['exports']['actualFillSequence'] = 'entryFillSequence'
    w.nodes.append(downstream)
    edge = next(e for e in w.edges if e.to_node_id == 'overnight')
    w.edges.append(edge.model_copy(update={'from_node_id':'overnight','to_node_id':'fill_consumer'}))
    row = dict(symbol='MNQ',timestamp='2025-09-30T09:30:00-04:00',timeframe='5m',open=100,high=102,low=99,close=101,volume=1,is_closed=True)
    result = await prime_state_machine_features(StrategyStudioWorkflowEngine(),w,
        precomputed_node_outputs={'frame':{'type':'feature_set','data':{'featureRows':[row]}}},before='2025-10-01T00:00:00-04:00')
    assert set(result.checkpoints) == {'overnight'}
    assert result.unprimed_nodes == ['fill_consumer']
    # Scored execution receives the original graph and the real ledger provider,
    # not a fabricated flat-feedback warmup. The first admitted entry becomes
    # visible only on the following scored bar.
    from ati_shared_sdk.common.execution_feedback import (
        EXECUTION_FEEDBACK_INPUT_KEY, ExecutionFeedbackLedger, ExecutionFeedbackScope,
        execution_feedback_workflow_hash,
    )
    scored_workflow=w.model_copy(deep=True)
    scored_workflow.nodes=[n for n in scored_workflow.nodes if n.node_id not in {'decision','output'}]
    scored_workflow.edges=[e for e in scored_workflow.edges if e.to_node_id not in {'decision','output'}]
    scored_workflow.output_node_id='fill_consumer'
    ledger=ExecutionFeedbackLedger(ExecutionFeedbackScope('backtest','fixture',execution_feedback_workflow_hash(scored_workflow),'MNQ','5m','fixture-source'))
    engine=StrategyStudioWorkflowEngine()
    checkpoints=dict(result.checkpoints); previous=dict(result.previous_rows)
    for index, stamp in enumerate(['2025-10-01T09:30:00-04:00','2025-10-01T09:35:00-04:00']):
        scored=dict(row,timestamp=stamp)
        snapshot=ledger.begin_bar(index,stamp)
        run=await engine.run(scored_workflow,inputs={'bar':scored,EXECUTION_FEEDBACK_INPUT_KEY:snapshot},
            variables={'__statefulIncrementalReplay__':True,'stateMachineCheckpoints':checkpoints,'stateMachinePreviousRows':previous},
            precomputed_node_outputs={'bars':{'type':'market_bars','data':{'bars':[scored]}},'frame':{'type':'feature_set','data':{'featureRows':[scored]}}},
            validate_workflow=False,emit_events=False,trusted_internal_replay=True)
        assert run.status=='completed',run.error
        node=next(n for n in run.node_runs if n.node_id=='fill_consumer')
        assert node.output['data']['latest']['actualFillSequence']==index
        for node in run.node_runs:
            if node.node_type=='feature.state_machine':
                checkpoints[node.node_id]=node.output['artifacts']['stateMachineCheckpoints']
                previous[node.node_id]=node.output['data']['latest']
        if index==0:
            assert ledger.record_applied_entry('fixture-order','fixture-entry',1,stamp)
        ledger.commit_bar(index)


@pytest.mark.parametrize('expression',["features['entryFillSequence']", "row.entryFillSequence"])
def test_dynamic_feedback_read_downstream_stays_unprimed(expression):
    w=workflow(); machine=next(n for n in w.nodes if n.node_id=='overnight')
    downstream=machine.model_copy(deep=True); downstream.node_id='fill_consumer'
    downstream.config['exports']['actualFillSequence']=expression
    w.nodes.append(downstream)
    edge=next(e for e in w.edges if e.to_node_id=='overnight')
    w.edges.append(edge.model_copy(update={'from_node_id':'overnight','to_node_id':'fill_consumer'}))
    projections={}; projected=_market_only_feedback_projection(w,projections)
    assert _warmup_plan(projected,{'frame'}|set(projections))[4]=={'overnight'}
