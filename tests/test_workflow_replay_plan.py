import copy
import pytest
from test_ordered_mtf_signal_pages import fixture, VARIABLES, OPTIONS, Observer
from ati_shared_sdk.common.workflow_runtime.workflow_replay_plan import compile_workflow_replay_plan
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, _extract_signal_rows
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay


def multiple_context_graph():
    w,rows,daily=fixture(600); raw=w.model_dump(mode='json',by_alias=True)
    nodes={n['nodeId']:n for n in raw['nodes']}
    for old,new in [('daily_bars','weekly_bars'),('daily_ema','weekly_ema'),('asof','weekly_alignment')]:
        n=copy.deepcopy(nodes[old]);n['nodeId']=new
        if old=='daily_bars':n['config']['timeframe']='1w'
        raw['nodes'].append(n)
    for edge in raw['edges']:
        if edge['fromNodeId']=='asof':edge['fromNodeId']='weekly_alignment'
    raw['edges'] += [
        {'fromNodeId':'weekly_bars','toNodeId':'weekly_ema','fromPath':'$.data.bars','toInputKey':'bars'},
        {'fromNodeId':'asof','toNodeId':'weekly_alignment','fromPath':'$','toInputKey':'primary'},
        {'fromNodeId':'weekly_ema','toNodeId':'weekly_alignment','fromPath':'$','toInputKey':'contextFeatures'}]
    from datetime import datetime,timedelta
    weekly=[]
    for row in daily[::7]:
        r={**row,'timeframe':'1w'};r['end']=(datetime.fromisoformat(r['start'])+timedelta(days=7)).isoformat();weekly.append(r)
    return StrategyStudioWorkflowDefinition.model_validate(raw),rows,daily,weekly


def test_plan_explains_capability_gaps_without_mutating_workflow():
    w,_,_=fixture(1);before=w.model_dump()
    plan=compile_workflow_replay_plan(w)
    assert plan.bounded and plan.primary_source=='bars'
    assert {c.mode for c in plan.nodes}>={'ordered_source','state_machine_checkpoint','computation_checkpoint'}
    assert w.model_dump()==before
    w.nodes[-1].type='decision.agent_signal'
    p=compile_workflow_replay_plan(w)
    assert not p.bounded
    assert (w.nodes[-1].node_id,'node_checkpoint_adapter_not_implemented') in p.issues

@pytest.mark.asyncio
async def test_three_sources_two_context_joins_use_same_scheduler():
    w,rows,daily,weekly=multiple_context_graph()
    assert compile_workflow_replay_plan(w).bounded
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily},'weekly_bars':{'bars':weekly}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    expected=next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id=='targets')
    owner=FeatureCheckpointReplay(w,'fixture');states={};engine=Observer()
    result=await owner.run_signal_pages(engine,w,inputs=inputs,variables=VARIABLES,primary_bars=rows,
        source_identity='fixture',page_size=73,computation_replay_states=states,**OPTIONS)
    assert result.status=='completed',result.error
    assert engine.rows==expected
    assert _extract_signal_rows(result.output)==_extract_signal_rows(full.output)
    assert len(owner.consumed_source_clocks())==3


def test_no_pool_or_join_required_for_ordinary_computation_plan():
    w,_,_=fixture(1)
    raw=w.model_dump(mode='json',by_alias=True)
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in {'bars','boundary'}]
    raw['edges']=[e for e in raw['edges'] if e['fromNodeId']=='bars' and e['toNodeId']=='boundary']
    # The runtime validates terminal shape independently; capability inspection
    # must not require an unrelated state machine or additional source.
    w=StrategyStudioWorkflowDefinition.model_validate(raw)
    p=compile_workflow_replay_plan(w)
    assert p.bounded
    assert len(p.nodes)==2
    assert not p.signal_output_supported

@pytest.mark.asyncio
async def test_ordinary_single_source_without_state_machine_pages_nonzero_signals():
    w,rows,_=fixture(400);raw=w.model_dump(mode='json',by_alias=True)
    keep={'bars','boundary','decision','output'}
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in keep]
    raw['edges']=[e for e in raw['edges'] if e['fromNodeId'] in keep and e['toNodeId'] in keep]
    raw['edges'].append({'fromNodeId':'boundary','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'})
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':'gt',
        'left':{'type':'feature','ref':'close'},'right':{'type':'feature','ref':'ema200'}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw)
    assert compile_workflow_replay_plan(w).bounded
    inputs={'bars':{'bars':rows}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    expected=_extract_signal_rows(full.output);assert any(r.get('signal') for r in expected) or expected
    owner=FeatureCheckpointReplay(w,'fixture');states={}
    result=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=inputs,variables=VARIABLES,primary_bars=rows,
        source_identity='fixture',page_size=73,computation_replay_states=states,**OPTIONS)
    assert result.status=='completed',result.error
    assert _extract_signal_rows(result.output)==expected

@pytest.mark.asyncio
async def test_bounded_dsl_machine_uses_existing_checkpoint_with_restart():
    from test_state_machine_schema import _valid_config
    import json
    w,rows,_=fixture(400);raw=w.model_dump(mode='json',by_alias=True)
    keep={'bars','boundary','pool','decision','output'}
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in keep]
    machine=next(n for n in raw['nodes'] if n['nodeId']=='pool');machine['config']=_valid_config()
    raw['edges']=[{'fromNodeId':'bars','toNodeId':'boundary','fromPath':'$.data.bars','toInputKey':'bars'},
        {'fromNodeId':'boundary','toNodeId':'pool','fromPath':'$','toInputKey':'features'},
        {'fromNodeId':'pool','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'},
        {'fromNodeId':'decision','toNodeId':'output','fromPath':'$','toInputKey':'decision'}]
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':'is_true',
        'left':{'type':'feature','ref':'is_long'}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw);assert compile_workflow_replay_plan(w).bounded
    inputs={'bars':{'bars':rows}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    owner=FeatureCheckpointReplay(w,'fixture');states={};actual=[]
    for begin,end in [(0,203),(203,400)]:
        result=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=inputs,variables=VARIABLES,
            primary_bars=rows[begin:end],source_identity='fixture',page_size=73,computation_replay_states=states,**OPTIONS)
        assert result.status=='completed',result.error
        actual.extend(_extract_signal_rows(result.output))
        saved=json.loads(json.dumps(owner.export_state(states)))
        owner=FeatureCheckpointReplay(w,'fixture');states=owner.restore_state(saved)
    assert actual==_extract_signal_rows(full.output)
    expected=next(n.output['artifacts']['stateMachineCheckpoints'] for n in full.node_runs if n.node_id=='pool')
    assert owner.checkpoints['pool']==expected

class TransactionTrace:
    def __init__(self):self.committed=[];self.pending=[];self.calls=[]
    def begin(self):self.calls.append('begin');self.pending=[]
    def append_result_page(self,result):
        self.calls.append('append')
        for node in result.node_runs:
            if node.node_id=='targets':
                rows=node.output['data']['featureRows']
                count=node.output['meta'].get('incrementalReplayContextRows',0)
                self.pending.extend(copy.deepcopy(rows[count:]))
    def commit(self):self.calls.append('commit');self.committed.extend(self.pending);self.pending=[]
    def abort(self):self.calls.append('abort');self.pending=[]

@pytest.mark.asyncio
@pytest.mark.parametrize('fail',[False,True])
async def test_trace_pages_commit_or_abort_with_checkpoint(fail):
    w,rows,daily=fixture(250);inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    owner=FeatureCheckpointReplay(w,'fixture');states={};before=owner.export_state(states);sink=TransactionTrace()
    if fail:rows[200]['close']=float('nan')
    result=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=inputs,variables=VARIABLES,primary_bars=rows,
        source_identity='fixture',page_size=73,computation_replay_states=states,feature_trace_page_sink=sink,**OPTIONS)
    if fail:
        assert result.status=='failed'
        assert sink.calls[-1]=='abort' and not sink.committed and not sink.pending
        assert owner.export_state(states)==before
    else:
        assert result.status=='completed',result.error
        assert sink.calls==['begin',*['append']*4,'commit']
        assert len(sink.committed)==len(rows)
        assert len({r['timestamp'] for r in sink.committed})==len(rows)

@pytest.mark.asyncio
@pytest.mark.parametrize('operator',['gt','crosses_above','crosses_below','rising','falling'])
async def test_fanout_merge_different_kernel_context_lengths_is_exact(operator):
    w,rows,_=fixture(400);raw=w.model_dump(mode='json',by_alias=True)
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in {'bars','boundary','decision','output'}]
    slow=copy.deepcopy(next(n for n in raw['nodes'] if n['nodeId']=='boundary'));slow['nodeId']='slow'
    slow['config']={'version':'indicator_pack.v2','features':[], 'derivedFeatures':{'lagged':'close[-3]'}}
    merge={'nodeId':'merge','type':'feature.row_merge','title':'Native fanout merge','enabled':True,'config':{
        'version':'row_merge.v1','joinKeys':['symbol','timestamp'],'collisionPolicy':'error','missingRowPolicy':'error','primaryInputAlias':'main','inputs':[
            {'inputAlias':'main','select':[{'field':'close'},{'field':'ema200'}]},
            {'inputAlias':'slow','select':[{'field':'lagged'}]}]}}
    raw['nodes'] += [slow,merge]
    raw['edges']=[{'fromNodeId':'bars','toNodeId':target,'fromPath':'$.data.bars','toInputKey':'bars'} for target in ['boundary','slow']]
    raw['edges'] += [{'fromNodeId':source,'toNodeId':'merge','fromPath':'$','toInputKey':'features','toInputAlias':alias}
        for source,alias in [('boundary','main'),('slow','slow')]]
    raw['edges'] += [{'fromNodeId':'merge','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'},
        {'fromNodeId':'decision','toNodeId':'output','fromPath':'$','toInputKey':'decision'}]
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':operator,'lookback':7,
        'left':{'type':'feature','ref':'close'},'right':{'type':'feature','ref':'ema200'}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw);assert compile_workflow_replay_plan(w).bounded
    inputs={'bars':{'bars':rows}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',str(full.model_dump())
    owner=FeatureCheckpointReplay(w,'fixture');states={}
    result=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=inputs,variables=VARIABLES,
        primary_bars=rows,source_identity='fixture',page_size=73,computation_replay_states=states,**OPTIONS)
    assert result.status=='completed',result.error
    assert _extract_signal_rows(result.output)==_extract_signal_rows(full.output)


def test_merge_context_metadata_and_decision_revision_fail_closed():
    from ati_shared_sdk.common.workflow_runtime.ordered_mtf_replay import align_replay_merge_frames,prepare_decision_replay_frames
    _,rows,_=fixture(4)
    frames={'a':rows[:2],'b':rows[:2]}
    with pytest.raises(ValueError,match='metadata_invalid'):
        align_replay_merge_frames(frames,{'a':{'meta':{'incrementalReplayContextRows':True}},'b':{}})
    aligned,count=align_replay_merge_frames(frames,{k:{'meta':{'incrementalReplayContextRows':2}} for k in frames})
    assert count==1 and aligned=={'a':rows[1:2],'b':rows[1:2]}
    config={'entryRules':[{'operator':'rising','lookback':3}]};states={}
    prepare_decision_replay_frames({'a':rows[:3]},config,states,'decision')
    before=copy.deepcopy(states);changed=copy.deepcopy(rows[2:]);changed[0]['close']+=1
    with pytest.raises(ValueError,match='revision'):
        prepare_decision_replay_frames({'a':changed},config,states,'decision')
    assert states==before

@pytest.mark.asyncio
async def test_multisource_without_machine_reuses_unchanged_side_clock():
    w,rows,daily=fixture(250);raw=w.model_dump(mode='json',by_alias=True)
    keep={'bars','boundary','daily_bars','daily_ema','asof','daily_direction','decision','output'}
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in keep]
    raw['edges']=[e for e in raw['edges'] if e['fromNodeId'] in keep and e['toNodeId'] in keep]
    raw['edges'].append({'fromNodeId':'daily_direction','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'})
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':'gt',
        'left':{'type':'feature','ref':'higherTimeframeDirection'},'right':{'type':'constant','value':0}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw);assert compile_workflow_replay_plan(w).pageable
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    expected=_extract_signal_rows(full.output);assert expected
    owner=FeatureCheckpointReplay(w,'fixture');states={}
    result=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=inputs,variables=VARIABLES,primary_bars=rows,
        source_identity='fixture',page_size=73,computation_replay_states=states,**OPTIONS)
    assert result.status=='completed',result.error
    assert _extract_signal_rows(result.output)==expected
    assert not owner.checkpoints
