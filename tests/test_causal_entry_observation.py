"""Synthetic fixture through actual SDK computation, fills and economic owners."""
import unittest
from copy import deepcopy
from datetime import UTC,datetime,timedelta
from ati_shared_sdk.common.historical_runtime.causal_entry_observation import CausalEntryObserver,causal_observation_scope,document,digest,request_identity
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace,trace_scope
from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.feature_config_registry import _market_regime_config

START=datetime(2025,1,2,14,30,tzinfo=UTC)

def fixture():
    config=_market_regime_config(efficiency=4,adx=3,regression=4,realized_volatility=4,bandwidth=4,percentile=8,confirm_bars=1,minimum_hold_bars=1)
    graph={'schemaVersion':'strategy-studio-workflow.v3','workflowId':'causal-fixture','name':'Synthetic causal fixture',
        'executionProfile':{'mode':'backtest','symbol':'QQQ','timeframe':'5m','timezone':'America/New_York'},
        'workflowConfig':{'evaluationMode':'vectorized','stateful':False},'outputContract':{'type':'trade_signal_batch','publishable':False},
        'runtimeSpecs':{'riskSpec':{'schemaVersion':'strategy-risk-overlay.v3','rules':[]},'eeSpec':{'schemaVersion':'strategy-exit-lifecycle.v3','rules':[{'ruleId':'stop','layer':'risk','semantic':'hard_stop.atr_multiple','enabled':True,'triggerParams':{'atrPeriod':3,'mode':'atr_multiple','unit':'atr','value':1.5}}]}},
        'nodes':[{'nodeId':'bars','type':'source.market_bars','title':'Bars','config':{'symbol':'QQQ','timeframe':'5m','lookbackBars':100}},
                 {'nodeId':'regime','type':'feature.market_regime_classifier','title':'Regime','config':config},
                 {'nodeId':'decision','type':'decision.signal_rule_engine','title':'Decision','config':{'version':'signal_rule_engine.dsl.v1','direction':'long_only','combine':'all',
                    'entryRules':[{'id':'rise','left':{'type':'bar','field':'close'},'operator':'gt','right':{'type':'bar','field':'open'}}],
                    'exitRules':[{'id':'fall','left':{'type':'bar','field':'close'},'operator':'lt','right':{'type':'bar','field':'open'}}]}},
                 {'nodeId':'signals','type':'execution.trade_signal_batch','title':'Signals','config':{}}],
        'edges':[{'fromNodeId':'bars','toNodeId':'regime','toInputKey':'primary','fromPath':'$'},
                 {'fromNodeId':'regime','toNodeId':'decision','toInputKey':'features','fromPath':'$'},
                 {'fromNodeId':'decision','toNodeId':'signals','toInputKey':'decision','fromPath':'$'}], 'outputNodeId':'signals'}
    workflow=StrategyStudioWorkflowDefinition.model_validate(graph)
    rows=[]
    for i in range(40):
        price=100+i*.1
        rows.append({'timestamp':START+timedelta(minutes=5*i),'open':price,'high':price+2,'low':price-2,'close':price+(1 if i%6<3 else -1),'volume':1000,'symbol':'QQQ','timeframe':'5m','is_closed':True})
    execution={'initialCash':100000,'defaultQuantity':10,'commissionModel':'IBKR_DEFAULT','feeProfileId':'fee_profile.ibkr_default.v1','fillModel':{'type':'next_bar_open'},'slippageModel':{'type':'fixed_ticks','ticks':1,'tickSize':.01},'flattenAtEnd':True}
    request={'timeframe':'5m','symbols':['QQQ'],'startTime':START.isoformat(),'endTime':(START+timedelta(minutes=200)).isoformat(),'execution':execution}
    spec={'phase':'DEV','nativePlanId':'fixture-plan','nativePlanHash':'a'*64,'workflowHash':digest(document(workflow)),'snapshotHash':'b'*64,'sourceReferencesHash':'c'*64,
          'executionRequestHash':request_identity(request),'startTime':request['startTime'],'endTime':request['endTime'],'timeframe':'5m',
          'axes':[{'axis':'trendEnter','role':'REGIME_FILTER','nodeId':'regime','nodeType':'feature.market_regime_classifier','nodeConfigHash':digest(config),'path':['thresholds','trendEnter'],'decisionNodeId':'decision'}]}
    return workflow,rows,execution,request,spec

async def run_fixture(*,observed=True,chunked=False,cached_signals=None,warmup=False):
    workflow,rows,execution,request,spec=fixture()
    runner=HistoricalReplayRunner(run_id='fixed-native-run',workflow=workflow,execution=execution,start=START,end=START+timedelta(minutes=200))
    observer=CausalEntryObserver(spec,run_id='fixed-native-run',workflow=workflow,request=request) if observed else None
    computed=[]
    compute=runner._try_compute_fast_signals
    def capture(*args,**kwargs):
        result=compute(*args,**kwargs) if cached_signals is None else deepcopy(cached_signals)
        computed.extend(deepcopy(result))
        return result
    runner._try_compute_fast_signals=capture
    runner._captured_signals=computed
    trace=NativeExecutionTrace('fixed-native-run',timeframe='5m')
    with trace_scope(trace),causal_observation_scope(observer):
        prefix=[{**rows[i%len(rows)],'timestamp':START-timedelta(minutes=5*(256-i))} for i in range(256)] if warmup else None
        result=await runner.run([rows[:20],rows[20:]] if chunked else [rows],total_bars=len(rows),unscored_context=prefix)
    return result,observer,runner,trace

class ActualSDKCausalTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_graph_fill_trade_observation_does_not_change_economics_or_identities(self):
        before,_,_,trace_before=await run_fixture(observed=False)
        after,observer,runner,trace_after=await run_fixture()
        self.assertEqual(before,after)
        self.assertEqual(trace_before.snapshot(),trace_after.snapshot())
        self.assertGreater(len(after['tradeEvents']),0)
        report=observer.snapshot(runner.state.trades,final_chunk=True)
        self.assertEqual(report['state'],'COMPLETE',report)
        self.assertEqual(report['tradeCount'],len(after['tradeEvents']))
        self.assertTrue(all(row['nativeOrderId'] and row['sourceSignalKey'] for row in report['records']))


    async def test_actual_chunked_graph_preserves_complete_causal_link_and_original_outputs(self):
        before,_,_,trace_before=await run_fixture(observed=False,chunked=True)
        after,observer,runner,trace_after=await run_fixture(chunked=True)
        self.assertEqual(before,after)
        self.assertEqual(trace_before.snapshot(),trace_after.snapshot())
        self.assertEqual(observer.snapshot(runner.state.trades,final_chunk=True)['state'],'COMPLETE')
        self.assertEqual(observer.snapshot(runner.state.trades,final_chunk=False)['state'],'HELD')

    async def test_old_cached_actual_signals_are_not_recomputed_or_given_observations(self):
        baseline,_,original,_=await run_fixture(observed=False)
        cached,observer,runner,_=await run_fixture(cached_signals=original._captured_signals)
        self.assertEqual(baseline,cached)
        result=observer.snapshot(runner.state.trades,final_chunk=True)
        self.assertEqual(result['state'],'HELD')
        self.assertIn('CAUSAL_ENTRY_OBSERVATION_MISSING',result['reasonCodes'])
        self.assertEqual(observer.signals,{})

    async def test_original_native_trade_change_partial_population_and_lost_chunk_are_held(self):
        _,observer,runner,_=await run_fixture()
        trades=[document(t) for t in runner.state.trades]
        changed=deepcopy(trades);changed[0]['commission']+=1
        for rows in (changed,trades[:-1],trades+[trades[0]]):
            self.assertEqual(observer.snapshot(rows,final_chunk=True)['state'],'HELD')

    async def test_actual_source_warmup_is_observed_but_only_dev_entries_exported(self):
        before,_,_,_=await run_fixture(observed=False,warmup=True)
        after,observer,runner,_=await run_fixture(warmup=True)
        self.assertEqual(before,after)
        report=observer.snapshot(runner.state.trades,final_chunk=True)
        self.assertEqual(report['state'],'COMPLETE',report)
        self.assertTrue(report['records'])
        self.assertTrue(all(row['observations']['trendEnter']['values']['marketRegime']!='UNKNOWN' for row in report['records']))
        self.assertTrue(all(datetime.fromisoformat(row['entryTime'])>=START for row in report['records']))

    def test_typed_source_alias_schema_window_and_holdout_fail_closed(self):
        workflow,_,_,request,spec=fixture()
        for mutate in (lambda x:x.update(phase='HOLDOUT'),lambda x:x.update(workflowHash='f'*64),
                       lambda x:x.update(endTime=x['startTime']),lambda x:x['axes'][0].update(path=['thresholds','invented']),
                       lambda x:x['axes'][0].update(nodeConfigHash='f'*64),lambda x:x['axes'][0].update(inputAlias='wrong')):
            wrong=deepcopy(spec);mutate(wrong)
            with self.subTest(wrong=wrong),self.assertRaises(ValueError):
                CausalEntryObserver(wrong,run_id='x',workflow=workflow,request=request)

    def test_duplicate_native_signal_same_facts_are_safe_conflicting_facts_are_held(self):
        workflow,rows,_,request,spec=fixture()
        observer=CausalEntryObserver(spec,run_id='x',workflow=workflow,request=request)
        signal={'timestamp':START.isoformat(),'symbol':'QQQ','action':'BUY','barIndex':0}
        row={**rows[0],'marketRegime':'TREND_LOW_VOL'}
        decision=next(n for n in workflow.nodes if n.node_id=='decision')
        classifier=next(n for n in workflow.nodes if n.node_id=='regime')
        observer.regime(classifier,[rows[0]],{},[row])
        observer.decision(decision,[signal,deepcopy(signal)],[row],None)
        self.assertEqual(len(observer.signals),1);self.assertFalse(observer.reasons)
        changed={**row,'marketRegime':'RANGE_LOW_VOL'}
        observer.regime(classifier,[rows[0]],{},[changed])
        observer.decision(decision,[signal],[changed],None)
        self.assertIn('CAUSAL_AMBIGUOUS_SIGNAL_OBSERVATION',observer.reasons)

    def test_source_available_only_after_entry_is_never_economic_evidence(self):
        workflow,rows,_,request,spec=fixture()
        observer=CausalEntryObserver(spec,run_id='x',workflow=workflow,request=request)
        row={**rows[0],'marketRegime':'TREND_LOW_VOL','availableAt':(START+timedelta(minutes=6)).isoformat()}
        signal={'timestamp':START.isoformat(),'symbol':'QQQ','action':'BUY','barIndex':0}
        decision=next(n for n in workflow.nodes if n.node_id=='decision')
        from ati_shared_sdk.common.historical_runtime.causal_entry_observation import observe_executed_decision,observe_executed_regime
        classifier=next(n for n in workflow.nodes if n.node_id=='regime')
        with causal_observation_scope(observer):
            observe_executed_regime(classifier,[row],{},[row])
            observe_executed_decision(decision,[signal],[row],None)
        self.assertIn('CAUSAL_OBSERVATION_INVALID',observer.reasons)
        self.assertFalse(observer.signals)


    def test_long_synthetic_signal_stream_keeps_only_current_batch_and_real_pending_reference(self):
        # State/memory contract only, not manufactured economic/DEV evidence.
        workflow,_,_,request,spec=fixture()
        spec['endTime']=(START+timedelta(days=1000)).isoformat()
        observer=CausalEntryObserver(spec,run_id='bounded-synthetic',workflow=workflow,request=request)
        classifier=next(n for n in workflow.nodes if n.node_id=='regime')
        decision=next(n for n in workflow.nodes if n.node_id=='decision')
        for batch in range(201):
            observer.begin_batch(None,512)
            source=[{'timestamp':START+timedelta(minutes=5*(batch*512+i)),'symbol':'QQQ','timeframe':'5m','is_closed':True} for i in range(512)]
            features=[{**row,'marketRegime':'TREND_LOW_VOL'} for row in source]
            signals=[{'timestamp':row['timestamp'],'symbol':'QQQ','action':'BUY','barIndex':i} for i,row in enumerate(source)]
            observer.regime(classifier,source,{},features);observer.decision(decision,signals,features,None)
            self.assertLessEqual(len(observer.signals),512)
            self.assertLessEqual(len(observer.regime_rows['regime']),512)
        self.assertFalse(observer.reasons)
        self.assertEqual(observer.trades,{})
        from types import SimpleNamespace
        pending=signals[-1];key=next(reversed(observer.signals))
        observer.begin_batch(SimpleNamespace(pending_order=SimpleNamespace(signal=pending)),1)
        self.assertEqual(len(observer.signals),1)
        self.assertEqual(observer.regime_rows,{})
        observer.begin_batch(None,10001)
        self.assertFalse(observer.batch_accepted)
        self.assertIn('CAUSAL_OBSERVATION_BATCH_BOUND_REQUIRED',observer.reasons)

if __name__=='__main__':unittest.main()
