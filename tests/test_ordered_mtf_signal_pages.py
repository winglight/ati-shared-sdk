"""Unchanged production graph; synthetic prices, no production run/market claim."""
import copy
import json
from pathlib import Path
from datetime import datetime,timedelta,timezone
import pytest
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine,_extract_signal_rows
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
from ati_shared_sdk.common.workflow_runtime.ordered_mtf_replay import supports_ordered_mtf_feature_replay

def fixture(n=1500):
    from test_source_oracle import inputs as oracle_inputs
    w=StrategyStudioWorkflowDefinition.model_validate(json.loads((Path(__file__).parent/'fixtures/tradeiq_mtf_observed_period.json').read_text()))
    start=datetime(2019,5,6,tzinfo=timezone.utc)
    rows=[]
    for i,raw in enumerate(oracle_inputs(n)):
        at=start+timedelta(minutes=5*i)
        rows.append({**{k:raw[k] for k in ('open','high','low','close','volume')},'symbol':'MNQ','timeframe':'5m',
            'timestamp':at.isoformat(),'start':at.isoformat(),'end':(at+timedelta(minutes=5)).isoformat(),'is_closed':True})
    daily=[]
    for i in range(70+n//288):
        at=start+timedelta(days=i-65);c=100+i*.5
        daily.append(dict(symbol='MNQ',timeframe='1d',timestamp=at.isoformat(),start=at.isoformat(),end=(at+timedelta(days=1)).isoformat(),
            open=c-.2,high=c+1,low=c-1,close=c,volume=1000.,is_closed=True))
    return w,rows,daily

VARIABLES={'runtimeMode':'backtest','symbol':'MNQ','timeframe':'5m'}
OPTIONS={'trusted_internal_replay':True,'compact_internal_replay':True}

class Observer(StrategyStudioWorkflowEngine):
    def __init__(self):super().__init__();self.rows=[]
    async def run(self,*args,**kwargs):
        result=await super().run(*args,**kwargs)
        if result.status=='completed':
            target=next(n.output for n in result.node_runs if n.node_id=='targets')
            for row in target['data']['featureRows']:
                if not self.rows or row['timestamp']>self.rows[-1]['timestamp']:self.rows.append(copy.deepcopy(row))
        return result

@pytest.mark.asyncio
@pytest.mark.parametrize('delayed',[False,True,'native'])
async def test_actual_graph_full_vs_pages_restart_and_nonzero_signals(delayed):
    w,rows,daily=fixture()
    if delayed=='native':
        for r in [*rows,*daily]:r.pop('start');r.pop('end')
    elif delayed:
        daily[64]['availableAt']='2019-05-16T00:00:00+00:00'
        daily[66]['revisionAvailableAt']='2019-05-14T00:00:00+00:00'
    data={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=data,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    expected=next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id=='targets')
    assert sum(r['tradeBuy']+r['tradeSell'] for r in expected)>0
    owner=FeatureCheckpointReplay(w,'synthetic-fixed-origin');states={};observed=Observer();signals=[]
    for start,end in [(0,600),(600,1200),(1200,1500)]:
        result=await owner.run_signal_pages(observed,w,inputs=data,variables=VARIABLES,primary_bars=rows[start:end],
            source_identity='synthetic-fixed-origin',page_size=137,computation_replay_states=states,**OPTIONS)
        assert result.status=='completed',result.error
        signals.extend(_extract_signal_rows(result.output))
        saved=json.loads(json.dumps(owner.export_state(states)))
        assert len(json.dumps(saved))<600_000
        owner=FeatureCheckpointReplay(w,'synthetic-fixed-origin');states=owner.restore_state(saved)
    assert observed.rows==expected
    assert signals==_extract_signal_rows(full.output)

@pytest.mark.asyncio
async def test_failed_later_page_does_not_commit_any_node_or_source_cursor():
    w,rows,daily=fixture(500);data={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    owner=FeatureCheckpointReplay(w,'source');states={}
    original=owner.export_state(states)
    rows[250]['close']=float('nan')
    try:
        result=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=data,variables=VARIABLES,primary_bars=rows,
            source_identity='source',page_size=137,computation_replay_states=states,**OPTIONS)
    except ValueError:pass
    else:assert result.status=='failed'
    assert owner.export_state(states)==original

def test_proof_rejects_unproven_topologies_without_changing_them():
    w,_,_=fixture(1)
    assert supports_ordered_mtf_feature_replay(w)
    bad=w.model_copy(deep=True);next(n for n in bad.nodes if n.type=='feature.asof_join').config['direction']='forward'
    assert not supports_ordered_mtf_feature_replay(bad)

    bad=w.model_copy(deep=True);next(n for n in bad.nodes if n.node_id=='daily_bars').config['timeframe']='1m'
    assert supports_ordered_mtf_feature_replay(bad)  # Source count/frequency is not a capability.

@pytest.mark.asyncio
@pytest.mark.parametrize('source',['bars','daily_bars'])
async def test_changed_actual_source_cursor_is_rejected_atomically(source):
    w,rows,daily=fixture(600);data={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    owner=FeatureCheckpointReplay(w,'source');states={}
    first=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=data,variables=VARIABLES,primary_bars=rows[:300],
        source_identity='source',page_size=137,computation_replay_states=states,**OPTIONS)
    assert first.status=='completed',first.error
    before=owner.export_state(states)
    revised=copy.deepcopy(data);at=owner.last_outputs[source]['sourceRow']['timestamp']
    next(r for r in revised[source]['bars'] if r['timestamp']==at)['close']+=.1
    with pytest.raises(ValueError,match='ordered_source_revision_requires_replay'):
        await owner.run_signal_pages(StrategyStudioWorkflowEngine(),w,inputs=revised,variables=VARIABLES,primary_bars=rows[300:],
            source_identity='source',page_size=137,computation_replay_states=states,**OPTIONS)
    assert owner.export_state(states)==before

@pytest.mark.asyncio
async def test_no_prior_htf_preserves_full_vector_null_warmup():
    w,rows,daily=fixture(500)
    daily=[r for r in daily if r['timestamp']>=rows[0]['timestamp']]
    data={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    full=await StrategyStudioWorkflowEngine().run(w,inputs=data,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    engine=Observer();owner=FeatureCheckpointReplay(w,'source')
    paged=await owner.run_signal_pages(engine,w,inputs=data,variables=VARIABLES,primary_bars=rows,
        source_identity='source',page_size=137,computation_replay_states={},**OPTIONS)
    assert paged.status=='completed',paged.error
    assert engine.rows==next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id=='targets')
    assert _extract_signal_rows(paged.output)==_extract_signal_rows(full.output)
