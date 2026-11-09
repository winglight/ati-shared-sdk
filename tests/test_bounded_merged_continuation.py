"""Finite formula dependencies, ADX and two machines share an exact page clock."""
import json
from pathlib import Path

import pytest
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
    FeatureCheckpointReplay, supports_bounded_feature_graph_replay,
)
from ati_shared_sdk.common.strategy_semantics.indicators import adx_series, adx_replay_series
from test_noise_graph_continuation import source_rows, inputs, VARIABLES


def graph():
    return StrategyStudioWorkflowDefinition.model_validate_json(
        (Path(__file__).parent/'fixtures/bounded_merged_features.json').read_text())


@pytest.mark.asyncio
async def test_all_features_signals_and_json_restart_match_whole_graph():
    w=graph();bars=source_rows(5);engine=StrategyStudioWorkflowEngine()
    assert supports_bounded_feature_graph_replay(w)
    full=await engine.run(w,inputs=inputs(bars),variables=VARIABLES)
    assert full.status=='completed', full.error
    expected={n.node_id:n.output for n in full.node_runs}
    checkpoint=FeatureCheckpointReplay(w,{'dataset':'synthetic'});states={};signals=[];max_bytes=0
    for a,b in zip([0,1,13,14,27,28,79,200],[1,13,14,27,28,79,200,len(bars)]):
        result=await checkpoint.run(engine,w,inputs=inputs(bars[a:b]),variables=VARIABLES,
            primary_bars=bars[a:b],source_identity=checkpoint.source_identity,
            computation_replay_states=states,trusted_internal_replay=True,emit_events=False)
        assert result.status=='completed',result.error
        clocks={r['timestamp'] for r in bars[a:b]}
        for node in result.node_runs:
            if not node.output or 'featureRows' not in node.output.get('data',{}):continue
            assert node.output['data']['featureRows']==[r for r in expected[node.node_id]['data']['featureRows'] if r['timestamp'] in clocks]
        signals.extend(result.output['data']['signals'])
        document=json.loads(json.dumps(checkpoint.export_state(states)))
        max_bytes=max(max_bytes,len(json.dumps(document)))
        restored=FeatureCheckpointReplay(w,checkpoint.source_identity)
        states=restored.restore_state(document);checkpoint=restored
        assert all(len(s['previous_rows'])<=14 for s in states.values())
        assert not any(checkpoint.previous_rows.values())
    assert signals==full.output['data']['signals']
    assert max_bytes<300000


@pytest.mark.asyncio
async def test_failed_merge_or_downstream_rolls_back_all_continuations():
    w=graph();bars=source_rows(1);engine=StrategyStudioWorkflowEngine();checkpoint=FeatureCheckpointReplay(w);states={}
    original=engine.run
    async def fail(workflow,**kw):
        result=await original(workflow,**kw)
        if workflow.output_node_id==w.output_node_id:result.status='failed'
        return result
    engine.run=fail
    result=await checkpoint.run(engine,w,inputs=inputs(bars),variables=VARIABLES,primary_bars=bars,
        trusted_internal_replay=True,computation_replay_states=states)
    assert result.status=='failed'
    assert states=={} and checkpoint.checkpoints=={} and checkpoint.owner is None


@pytest.mark.parametrize('length,smoothing',[(1,1),(3,5),(14,14)])
def test_adx_seed_gaps_and_boundaries_match_original(length,smoothing):
    bars=source_rows(3);high=[b['high'] for b in bars];low=[b['low'] for b in bars];close=[b['close'] for b in bars]
    close[100]=None;high[150]=None
    expected=adx_series(high,low,close,length,smoothing);state={};actual=([],[],[])
    for a,b in zip([0,1,3,14,27,28,101,152],[1,3,14,27,28,101,152,len(bars)]):
        result=adx_replay_series(high[a:b],low[a:b],close[a:b],length,smoothing,state=state)
        for destination,values in zip(actual,result):destination.extend(values)
    assert actual==expected
    assert len(state['dx_seed'])<=smoothing and max(map(len,state['seeds']))<=length


def test_adx_noncausal_legacy_seed_is_explicitly_rejected():
    # Legacy all-flat DX can backfill an earlier output from future values.
    with pytest.raises(ValueError,match='adx_replay_seed_unproven'):
        adx_replay_series([1]*50,[1]*50,[1]*50,14,14,state={})


@pytest.mark.parametrize('change',['unbounded','calendar','join','cache','conditional'])
def test_unknown_or_unbounded_graphs_keep_full_history(change):
    w=graph();nodes={n.node_id:n for n in w.nodes}
    if change=='unbounded':
        nodes['bars_frame'].config['computations'][0]['parameters']['expression']='rolling_mean(close, 100)'
    elif change=='calendar':
        nodes['bars_frame'].config['computations'][0]['parameters']['expression']='session_high()'
    elif change=='join':nodes['merged_features'].config['missingRowPolicy']='null'
    elif change=='cache':nodes['bars_frame'].config['useCache']=True
    else:w.edges[0].when='true'
    assert not supports_bounded_feature_graph_replay(w)


@pytest.mark.asyncio
async def test_large_initial_warmup_is_paged_and_retains_only_execution_signals():
    w=graph();bars=source_rows(10);primary=bars[-200:];engine=StrategyStudioWorkflowEngine()
    full=await engine.run(w,inputs=inputs(bars),variables=VARIABLES)
    assert full.status=='completed',full.error
    clocks={r['timestamp'] for r in primary}
    expected=[s for s in full.output['data']['signals'] if s['timestamp'] in clocks]
    observed=[];original=engine.run
    async def observe(workflow,**options):
        observed.append(len(options['inputs']['market_source']['bars']))
        return await original(workflow,**options)
    engine.run=observe
    checkpoint=FeatureCheckpointReplay(w);states={}
    result=await checkpoint.run_signal_pages(engine,w,inputs=inputs(bars),variables=VARIABLES,
        primary_bars=primary,computation_replay_states=states,trusted_internal_replay=True,
        compact_internal_replay=True,emit_events=False,page_size=97)
    assert result.status=='completed',result.error
    assert result.output['data']['signals']==expected
    assert max(observed)<=97 and len(observed)>3
    assert all(s['count']==len(bars) for s in states.values())


@pytest.mark.asyncio
async def test_failed_late_warmup_page_rolls_back_entire_call():
    import copy
    w=graph();bars=source_rows(5);engine=StrategyStudioWorkflowEngine();checkpoint=FeatureCheckpointReplay(w);states={}
    original=engine.run;calls=0
    async def fail(workflow,**options):
        nonlocal calls
        result=await original(workflow,**options)
        if workflow.output_node_id==w.output_node_id:
            calls+=1
            if calls==3:result.status='failed'
        return result
    engine.run=fail
    before=copy.deepcopy(checkpoint.export_state(states))
    result=await checkpoint.run_signal_pages(engine,w,inputs=inputs(bars),variables=VARIABLES,
        primary_bars=bars[-50:],computation_replay_states=states,trusted_internal_replay=True,
        compact_internal_replay=True,emit_events=False,page_size=79)
    assert result.status=='failed' and calls==3
    assert checkpoint.export_state(states)==before
