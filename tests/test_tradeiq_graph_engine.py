import sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
from test_source_oracle import inputs,pipeline
from tradeiq_graph_fixture import core_graph
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
import pytest

def envelope(rows):return {'type':'feature_set','data':{'featureRows':rows,'latest':rows[-1]if rows else None,'rows':len(rows)},'artifacts':{'bars':rows},'meta':{'featureNames':list(rows[0])if rows else []}}
@pytest.mark.asyncio
async def test_actual_engine_matches_pure_original_core():
 rows=inputs(200);expected,_=pipeline(rows)
 engine=StrategyStudioWorkflowEngine();w=core_graph()
 result=await engine.run(w,variables={'runtimeMode':'backtest'},precomputed_node_outputs={'boundary':envelope(rows),'bars':{'type':'market_bars','data':{'bars':rows,'symbol':'TEST','timeframe':'5m'}}})
 assert result.status=='completed',(result.error,[v.model_dump()for v in result.validation_issues],[(n.node_id,n.error)for n in result.node_runs])
 actual=result.output['data']['featureRows']
 for a,b in zip(actual,expected):
  for key in ('tradeBuy','tradeSell','trendBuy','reversalBuy','targetTouched','stopTouched','signalEvidence','hypotheticalTargetState'):assert a[key]==b[key]
 assert len(json.dumps(w.model_dump(by_alias=True)))<30000


def raw_inputs(n=400):
 from datetime import datetime,timedelta
 rows=inputs(n)
 for i,r in enumerate(rows):
  for k in ('structurePivotHigh','structurePivotLow','internalPivotHigh','internalPivotLow','liquidityValue'):r.pop(k)
  start=datetime.fromisoformat(r['timestamp']);r['start']=start.isoformat();r['end']=(start+timedelta(minutes=5)).isoformat()
  r['syntheticDayIdentity']='SYNTHETIC_TEST_ONLY_DAY_'+str(i//70)
  r['syntheticWeekIdentity']='SYNTHETIC_TEST_ONLY_WEEK_'+str(i//210)
 return rows

async def execute(w,rows,*,cp=None,previous=None,computation=None):
 return await StrategyStudioWorkflowEngine().run(w,variables={'runtimeMode':'backtest','__statefulIncrementalReplay__':bool(cp),'stateMachineCheckpoints':cp or {},'stateMachinePreviousRows':previous or {}},precomputed_node_outputs={'boundary':envelope(rows),'bars':{'type':'market_bars','data':{'bars':rows,'symbol':'TEST','timeframe':'5m'}}},trusted_internal_replay=True,computation_replay_states=computation)

@pytest.mark.asyncio
async def test_actual_main_event_pool_graph_and_checkpoint_restart():
 from tradeiq_graph_fixture import full_graph
 from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import encode_replay_state,decode_replay_state
 from copy import deepcopy
 rows=raw_inputs();w=full_graph();full=await execute(w,rows,computation={})
 assert full.status=='completed',(full.error,[v.model_dump()for v in full.validation_issues],[(n.node_id,n.error)for n in full.node_runs])
 all_rows=[];cp={};prev={};computation={}
 for i in range(0,len(rows),73):
  r=await execute(w,rows[i:i+73],cp=cp,previous=prev,computation=computation)
  assert r.status=='completed',(i,r.error,[(n.node_id,n.error)for n in r.node_runs])
  # Each fresh bar occurs once in final output; context rows are diagnostic only.
  fresh=[x for x in r.output['data']['featureRows']if x['barIndex']>=i]
  all_rows+=fresh
  for n in r.node_runs:
   if n.node_type=='feature.state_machine':
    cp[n.node_id]=n.output['artifacts']['stateMachineCheckpoints'];prev[n.node_id]=n.output['data']['latest']
  cp=json.loads(json.dumps(cp));prev=json.loads(json.dumps(prev));computation=decode_replay_state(json.loads(json.dumps(encode_replay_state(computation))))
 expected=full.output['data']['featureRows']
 assert len(all_rows)==len(expected)
 for a,b in zip(all_rows,expected):
  for key in ('liquidityValue','structureDirection','dealingZone','inducementDirection','tradeBuy','tradeSell','targetTouched','stopTouched','signalEvidence','hypotheticalTargetState'):assert a[key]==b[key],(a['barIndex'],key)

@pytest.mark.asyncio
async def test_missing_period_identity_fails_no_calendar_guess():
 from tradeiq_graph_fixture import full_graph
 rows=raw_inputs(80)
 for r in rows:r.pop('syntheticWeekIdentity')
 states={}
 result=await execute(full_graph(),rows,computation=states)
 assert states=={}, "failed graph must not commit successful upstream computation states"
 assert result.status=='failed'
 assert any('authoritative period identity required'in str(n.error)for n in result.node_runs)

@pytest.mark.asyncio
async def test_existing_daily_asof_chain_is_causal_and_no_new_mtf_node():
 from tradeiq_graph_fixture import multi_timeframe_graph
 from datetime import datetime,timedelta,timezone
 w=multi_timeframe_graph();rows=raw_inputs(600)
 for r in rows:r.pop('higherTimeframeDirection')
 start=datetime(2019,10,20,tzinfo=timezone.utc);daily=[]
 for i in range(77):
  t=start+timedelta(days=i);c=100.+i*.5
  daily.append({'symbol':'TEST','timeframe':'1d','start':t.isoformat(),'end':(t+timedelta(days=1)).isoformat(),'timestamp':(t+timedelta(days=1)).isoformat(),'open':c-.2,'high':c+1.,'low':c-1.,'close':c,'volume':1000.,'is_closed':True})
 result=await StrategyStudioWorkflowEngine().run(w,variables={'runtimeMode':'backtest'},precomputed_node_outputs={'boundary':envelope(rows),'bars':{'type':'market_bars','data':{'bars':rows,'symbol':'TEST','timeframe':'5m'}},'daily_bars':{'type':'market_bars','data':{'bars':daily,'symbol':'TEST','timeframe':'1d'}}})
 assert result.status=='completed',(result.error,[v.model_dump()for v in result.validation_issues],[(n.node_id,n.error)for n in result.node_runs])
 asof=next(n.output for n in result.node_runs if n.node_id=='asof')['data']['featureRows']
 assert all(r['tf_1d__higherTimeframeDirection']==1 for r in asof)
 assert sum(n.type=='feature.state_machine'for n in w.nodes)==1
 assert not any(n.type not in {'source.market_bars','feature.indicator_pack','feature.computation_transform','feature.state_machine','feature.asof_join'}for n in w.nodes)

@pytest.mark.asyncio
async def test_real_source_inputs_no_precomputed_boundary():
 from tradeiq_graph_fixture import executable_source_graph
 from datetime import datetime,timedelta,timezone
 w=executable_source_graph();rows=raw_inputs(600)
 for r in rows:
  for key in ('higherTimeframeDirection','atr','volumeAverage','ema200'):r.pop(key)
 start=datetime(2019,10,20,tzinfo=timezone.utc);daily=[]
 for i in range(77):
  t=start+timedelta(days=i);c=100.+i*.5
  daily.append({'symbol':'TEST','timeframe':'1d','start':t.isoformat(),'end':(t+timedelta(days=1)).isoformat(),'timestamp':(t+timedelta(days=1)).isoformat(),'open':c-.2,'high':c+1.,'low':c-1.,'close':c,'volume':1000.,'is_closed':True})
 result=await StrategyStudioWorkflowEngine().run(w,inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}},variables={'runtimeMode':'backtest'})
 assert result.status=='completed',(result.error,[v.model_dump()for v in result.validation_issues],[(n.node_id,n.error)for n in result.node_runs])
 assert len(result.output['data']['featureRows'])==600
 assert all(n.status=='completed'for n in result.node_runs)
 # Mutating unavailable future HTF bars must not affect any emitted feature.
 from copy import deepcopy
 changed=deepcopy(daily)
 for d in changed:
  if datetime.fromisoformat(d['end'])>datetime.fromisoformat(rows[-1]['end']):
   for key in ('open','high','low','close'):d[key]*=10
 replay=await StrategyStudioWorkflowEngine().run(w,inputs={'bars':{'bars':rows},'daily_bars':{'bars':changed}},variables={'runtimeMode':'backtest'})
 assert replay.status=='completed',replay.error
 assert replay.output['data']['featureRows']==result.output['data']['featureRows']
