from copy import deepcopy
from types import SimpleNamespace as N
import asyncio
import pytest
from ati_shared_sdk.common.historical_runtime.signals import HistoricalWorkflowSignalsMixin
from ati_shared_sdk.common.historical_runtime.feature_trace_pages import HistoricalFeatureTracePages, HistoricalFeatureTraceRows
from ati_shared_sdk.common.historical_runtime.event_rows import ReplayEventRows
from ati_shared_sdk.common.runtime_parity import canonicalize_runtime_feature_trace
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from test_ordered_mtf_signal_pages import fixture


def extract(run):
    return canonicalize_runtime_feature_trace([{'nodeId': n.node_id, 'nodeType': n.node_type,
        'output': n.output} for n in run.node_runs if n.status == 'completed' and n.node_type.startswith('feature.')])

class Consumer(HistoricalWorkflowSignalsMixin):
    _extract_historical_feature_trace = staticmethod(extract)
    _timeframe_seconds = staticmethod(lambda tf: 300)
    _coerce_timestamp = staticmethod(lambda t: t)
    def __init__(self, engine, inputs): self._historical_workflow_engine, self.inputs = engine, inputs
    def _build_vector_workflow_inputs(self, *a, **kw): return self.inputs

class SmallPages(FeatureCheckpointReplay):
    async def run_signal_pages(self, *args, **kwargs):
        return await super().run_signal_pages(*args, **kwargs, page_size=73)
    async def run(self,*args,**kwargs):
        assert len(kwargs['primary_bars']) <= 73, 'trace must not disable checkpoint pages'
        return await super().run(*args,**kwargs)


def test_actual_signal_consumer_trace_pages_equal_full_canonical_evidence():
    w, rows, daily = fixture(600)
    daily = [row for row in daily if row['end'] <= rows[-1]['end']]
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    req=N(symbols=['MNQ'],timeframe='5m',parameters=N(workflow_variables={},strategy_inputs={}))
    expected_trace=[]
    expected=Consumer(StrategyStudioWorkflowEngine(),inputs)._try_compute_full_workflow_signal_rows(w,rows,req,feature_trace_sink=expected_trace)
    with_store=HistoricalFeatureTraceRows()
    try:
        cp=SmallPages(w,'test');bag={}
        actual=Consumer(StrategyStudioWorkflowEngine(),inputs)._try_compute_full_workflow_signal_rows(w,rows,req,
            feature_trace_sink=with_store,feature_checkpoint_replay=cp,computation_replay_states=bag)
        assert actual==expected
        assert canonicalize_runtime_feature_trace(with_store)==canonicalize_runtime_feature_trace(expected_trace)
        assert len(with_store)>0 and bag and cp.last_primary_time
    finally:with_store.close()


def test_disk_atomic_append_failure_preserves_all_previous_evidence():
    target=HistoricalFeatureTraceRows()
    try:
        target.append({'timestamp':'2020-01-01','value':'old'})
        def broken():
            yield {'value':'new'}
            raise RuntimeError('decode failed')
        with pytest.raises(RuntimeError):target.extend_atomic(broken())
        assert list(target)==[{'timestamp':'2020-01-01','value':'old'}]
        target.extend_atomic([{'value':'new'}]);assert len(target)==2
        target.clear();assert list(target)==[]
    finally:target.close()


def test_page_projection_does_not_mutate_result_and_abort_drops_pending():
    target=HistoricalFeatureTraceRows()
    result=N(node_runs=[N(output={'type':'feature_set','data':{'featureRows':[{'x':1},{'x':2}]},
        'meta':{'incrementalReplayContextRows':1}})])
    original=deepcopy(result)
    sink=HistoricalFeatureTracePages(target,lambda r:r.node_runs[0].output['data']['featureRows'])
    try:
        sink.begin();sink.append_result_page(result);assert len(target)==0
        assert result.node_runs[0].output==original.node_runs[0].output
        sink.abort();assert len(target)==0
        sink.begin();sink.append_result_page(result);sink.commit();assert list(target)==[{'x':2}]
    finally:sink.abort();target.close()


def test_trace_append_failure_rolls_back_native_owner_and_all_evidence():
    w,rows,daily=fixture(160)
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    req=N(symbols=['MNQ'],timeframe='5m',parameters=N(workflow_variables={},strategy_inputs={}))
    cp=SmallPages(w,'test');bag={};consumer=Consumer(StrategyStudioWorkflowEngine(),inputs)
    calls=[]
    def failing_extract(run):
        calls.append(1)
        if len(calls)==2:raise RuntimeError('trace failure')
        return extract(run)
    consumer._extract_historical_feature_trace=failing_extract
    target=HistoricalFeatureTraceRows()
    try:
        target.append({'old':'evidence'})
        before=deepcopy(cp.export_state(bag))
        with pytest.raises(RuntimeError,match='trace failure'):
            consumer._try_compute_full_workflow_signal_rows(w,rows,req,feature_trace_sink=target,
                feature_checkpoint_replay=cp,computation_replay_states=bag)
        assert cp.export_state(bag)==before
        assert list(target)==[{'old':'evidence'}]
    finally:target.close()


def test_future_preloaded_context_is_not_computed_for_trace_compatibility():
    # Legacy full-vector diagnostics included unused future HTF outputs. Paging
    # must NOT evaluate them or advance native cursors merely to match that hash.
    w,rows,daily=fixture(160)
    req=N(symbols=['MNQ'],timeframe='5m',parameters=N(workflow_variables={},strategy_inputs={}))
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    cp=SmallPages(w,'test');bag={};target=HistoricalFeatureTraceRows()
    try:
        Consumer(StrategyStudioWorkflowEngine(),inputs)._try_compute_full_workflow_signal_rows(w,rows,req,
            feature_trace_sink=target,feature_checkpoint_replay=cp,computation_replay_states=bag)
        daily_trace=next(row for row in canonicalize_runtime_feature_trace(target) if row['nodeId']=='daily_ema')
        observed=daily_trace['output']['data']['featureRows']
        assert observed and all(row['end']<=rows[-1]['end'] for row in observed)
        assert cp.last_outputs['daily_bars']['sourceRow']['end']<=rows[-1]['end']
        assert daily[-1]['end']>rows[-1]['end']
    finally:target.close()


@pytest.mark.parametrize("preload_future", [False, True])
def test_empty_htf_then_first_closed_bar_after_restart_never_seeds_future(preload_future):
    import json
    from test_ordered_mtf_signal_pages import VARIABLES, OPTIONS, Observer
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import _extract_signal_rows
    w,rows,daily=fixture(600)
    daily=[r for r in daily if r['start']>=rows[0]['start']]
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    async def run():
        full=await StrategyStudioWorkflowEngine().run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
        assert full.status=='completed',full.error
        owner=FeatureCheckpointReplay(w,'test');states={};observer=Observer();signals=[]
        trace=HistoricalFeatureTraceRows();sink=HistoricalFeatureTracePages(trace,extract)
        for a,b in [(0,160),(160,350),(350,600)]:
            page_inputs = inputs if preload_future else {**inputs, 'daily_bars': {'bars':[r for r in daily if r['end']<=rows[b-1]['end']]}}
            result=await owner.run_signal_pages(observer,w,inputs=page_inputs,variables=VARIABLES,
                primary_bars=rows[a:b],source_identity='test',page_size=73,computation_replay_states=states,feature_trace_page_sink=sink,**OPTIONS)
            assert result.status=='completed',result.error
            signals.extend(_extract_signal_rows(result.output))
            if b==160:
                assert 'daily_bars' not in owner.consumed_source_clocks()
                assert 'daily_ema' not in states
            else:
                assert owner.last_outputs['daily_bars']['sourceRow']['end']<=rows[b-1]['end']
            snapshot=json.loads(json.dumps(owner.export_state(states)))
            owner=FeatureCheckpointReplay(w,'test');states=owner.restore_state(snapshot)
        assert signals==_extract_signal_rows(full.output)
        try: canonicalize_runtime_feature_trace(trace)
        finally: trace.close()
        expected=next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id=='targets')
        for a,b in zip(observer.rows,expected):
            # Same computed state/signals, never a fabricated secondary source.
            for field in ('tradeBuy','tradeSell','higherTimeframeDirection','liquidityLevels'):
                assert a.get(field)==b.get(field)
    asyncio.run(run())


def test_no_prior_htf_does_not_compute_future_trace_or_cursor():
 w,rows,daily=fixture(160)
 daily=[r for r in daily if r['end']>rows[-1]['end']]
 assert daily
 req=N(symbols=['MNQ'],timeframe='5m',parameters=N(workflow_variables={},strategy_inputs={}))
 cp=SmallPages(w,'test');bag={};target=HistoricalFeatureTraceRows()
 try:
  Consumer(StrategyStudioWorkflowEngine(),{'bars':{'bars':rows},'daily_bars':{'bars':daily}})._try_compute_full_workflow_signal_rows(w,rows,req,feature_trace_sink=target,feature_checkpoint_replay=cp,computation_replay_states=bag)
  trace=canonicalize_runtime_feature_trace(target)
  observed=[r for n in trace if n['nodeId']=='daily_ema' for r in n['output']['data']['featureRows']]
  assert all(r['end']<=rows[-1]['end'] for r in observed), 'future HTF computed into trace'
  cursor=cp.last_outputs.get('daily_bars',{}).get('sourceRow')
  assert cursor is None or cursor['end']<=rows[-1]['end']
 finally:target.close()

def test_no_authorized_htf_rows_needs_no_future_seed():
 w,rows,daily=fixture(160)
 req=N(symbols=['MNQ'],timeframe='5m',parameters=N(workflow_variables={},strategy_inputs={}))
 cp=SmallPages(w,'test');bag={};target=HistoricalFeatureTraceRows()
 try:
  Consumer(StrategyStudioWorkflowEngine(),{'bars':{'bars':rows},'daily_bars':{'bars':[]}})._try_compute_full_workflow_signal_rows(w,rows,req,feature_trace_sink=target,feature_checkpoint_replay=cp,computation_replay_states=bag)
  assert 'daily_bars' not in cp.consumed_source_clocks()
 finally:target.close()


def test_zero_row_schema_materializes_only_after_consumption_and_failure_is_atomic():
    store=HistoricalFeatureTraceRows()
    def observation(rows,meta,placeholder=False):
        return {'nodeId':'htf','nodeType':'feature.indicator_pack',
                'output':{'type':'feature_set','data':{'featureRows':rows},'meta':meta},
                **({'_emptySchemaPending':True} if placeholder else {})}
    empty=observation([],{'featureNames':['declared']},True)
    actual=observation([{'timestamp':'2020-01-01','value':1}],{'featureNames':['actual']})
    try:
        store.publish([empty]);prior=list(store)
        def failure():
            yield actual
            raise RuntimeError('commit interruption')
        with pytest.raises(RuntimeError):store.publish(failure())
        assert list(store)==prior and not store._resolved_meta
        assert canonicalize_runtime_feature_trace(store)[0]['output']['data']['featureRows']==[]
        store.publish([actual])
        assert canonicalize_runtime_feature_trace(store)==canonicalize_runtime_feature_trace([actual])
        before=list(store)
        with pytest.raises(ValueError,match='metadata is inconsistent'):
            store.publish([observation([{'value':2}],{'featureNames':['other']})])
        assert list(store)==before
    finally:store.close()


def test_wide_page_evidence_is_stored_as_bounded_row_chunks_without_loss():
    store=HistoricalFeatureTraceRows()
    rows=[{'i':i,'payload':'x'*2000} for i in range(5000)]
    observation={'nodeId':'wide','nodeType':'feature.indicator_pack',
                 'output':{'type':'feature_set','data':{'featureRows':rows},'meta':{}}}
    sink=HistoricalFeatureTracePages(store,lambda result:[observation])
    try:
        sink.begin();sink.append_result_page(N(node_runs=[]));sink.commit()
        assert len(store)==40
        assert all(len(record['output']['data']['featureRows'])<=128 for record in store)
        assert [r for record in store for r in record['output']['data']['featureRows']]==rows
    finally:sink.abort();store.close()


@pytest.mark.parametrize('via_merge',[False,True])
def test_secondary_machine_and_merge_preserve_empty_warmup_without_state(via_merge):
    from test_state_machine_schema import _valid_config
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from test_ordered_mtf_signal_pages import VARIABLES, OPTIONS
    w,rows,daily=fixture(400);daily=[r for r in daily if r['start']>=rows[0]['start'] and r['end']<=rows[-1]['end']];raw=w.model_dump(mode='json',by_alias=True)
    raw['nodes'].append({'nodeId':'daily_state','title':'Daily state','type':'feature.state_machine','config':_valid_config()})
    raw['edges']=[e for e in raw['edges'] if not (e['fromNodeId']=='daily_ema' and e['toNodeId']=='asof')]
    raw['edges'].append({'fromNodeId':'daily_ema','toNodeId':'daily_state','fromPath':'$','toInputKey':'features'})
    last='daily_state'
    if via_merge:
        raw['nodes'].append({'nodeId':'daily_merge','title':'Daily merge','type':'feature.row_merge','config':{
            'version':'row_merge.v1','joinKeys':['symbol','timestamp'],'collisionPolicy':'error','missingRowPolicy':'error','primaryInputAlias':'main',
            'inputs':[{'inputAlias':'main','select':[{'field':x} for x in ['close','dailyEma','timeframe','end']]},
                      {'inputAlias':'state','select':[{'field':'is_long'}]}]}})
        raw['edges'] += [{'fromNodeId':source,'toNodeId':'daily_merge','fromPath':'$','toInputKey':'features','toInputAlias':alias}
                         for source,alias in [('daily_ema','main'),('daily_state','state')]]
        last='daily_merge'
    raw['edges'].append({'fromNodeId':last,'toNodeId':'asof','fromPath':'$','toInputKey':'contextFeatures'})
    w=StrategyStudioWorkflowDefinition.model_validate(raw)
    async def run():
        import json
        from ati_shared_sdk.common.workflow_runtime.workflow_engine import _extract_signal_rows
        cp=FeatureCheckpointReplay(w,'empty');bag={};signals=[]
        for a,b in [(0,160),(160,400)]:
            out=await cp.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs={'bars':{'bars':rows[:b]},
                'daily_bars':{'bars':[r for r in daily if r['end']<=rows[b-1]['end']]}},
                variables=VARIABLES,primary_bars=rows[a:b],source_identity='empty',page_size=73,computation_replay_states=bag,**OPTIONS)
            assert out.status=='completed',out.error
            signals.extend(_extract_signal_rows(out.output))
            if b==160:
                assert 'daily_state' not in cp.checkpoints and 'daily_ema' not in bag
                assert 'daily_bars' not in cp.consumed_source_clocks()
            saved=json.loads(json.dumps(cp.export_state(bag)))
            cp=FeatureCheckpointReplay(w,'empty');bag=cp.restore_state(saved)
        reference=FeatureCheckpointReplay(w,'empty');reference_bag={}
        full=await reference.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}},
            variables=VARIABLES,primary_bars=rows,source_identity='empty',page_size=4096,computation_replay_states=reference_bag,**OPTIONS)
        assert full.status=='completed',full.error
        assert signals==_extract_signal_rows(full.output)
        assert cp.checkpoints['daily_state']==reference.checkpoints['daily_state']
        assert cp.consumed_source_clocks()==reference.consumed_source_clocks()
    asyncio.run(run())


@pytest.mark.parametrize('native_start',[False,True])
def test_declared_schema_artifact_identical_for_one_page_and_restarted_small_pages(native_start):
    import json
    from test_ordered_mtf_signal_pages import VARIABLES, OPTIONS
    w,rows,daily=fixture(400)
    daily=[r for r in daily if r['start']>=rows[0]['start'] and r['end']<=rows[-1]['end']]
    for r in daily:
        r['dynamicSourceEvidence']='preserved'
        if native_start:r.pop('start')
    async def run(page_size,chunks):
        owner=FeatureCheckpointReplay(w,'schema');states={};store=HistoricalFeatureTraceRows()
        sink=HistoricalFeatureTracePages(store,extract)
        try:
            for a,b in chunks:
                available=[r for r in daily if r['end']<=rows[b-1]['end']]
                out=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,
                    inputs={'bars':{'bars':rows[:b]},'daily_bars':{'bars':available}},variables=VARIABLES,
                    primary_bars=rows[a:b],source_identity='schema',page_size=page_size,
                    computation_replay_states=states,feature_trace_page_sink=sink,**OPTIONS)
                assert out.status=='completed',out.error
                snapshot=json.loads(json.dumps(owner.export_state(states)))
                owner=FeatureCheckpointReplay(w,'schema');states=owner.restore_state(snapshot)
            result=canonicalize_runtime_feature_trace(store)
            daily_node=next(x for x in result if x['nodeId']=='daily_ema')
            assert daily_node['output']['data']['featureRows'][0]['dynamicSourceEvidence']=='preserved'
            return result
        finally:store.close()
    full=asyncio.run(run(4096,[(0,400)]))
    paged=asyncio.run(run(73,[(0,160),(160,400)]))
    assert paged==full
