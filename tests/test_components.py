import sys,types,importlib
from pathlib import Path
from datetime import datetime,timedelta,timezone
from copy import deepcopy
import pytest
ROOT=Path(__file__).parents[1]/'src/ati_shared_sdk/common/strategy_semantics'
pkg=types.ModuleType('rebuilt_kernels');pkg.__path__=[str(ROOT)];sys.modules['rebuilt_kernels']=pkg
def mod(name):return importlib.import_module('rebuilt_kernels.'+name)
def bar(i,**kwargs):
 r=dict(symbol='TEST',timeframe='5m',timestamp=(datetime(2020,1,1,tzinfo=timezone.utc)+timedelta(minutes=5*i)).isoformat(),open=100.,high=105.,low=95.,close=100.,is_closed=True,barIndex=i)
 r.update(kwargs);return r

def test_structure_both_breaks_order_and_once():
 m=mod('market_structure');rows=[bar(0,structurePivotHigh=99.,structurePivotLow=101.),bar(1,structurePivotHigh=None,structurePivotLow=None)]
 out,cp=m.scan_market_structure(rows,{})
 assert out[0]['structureBrokeUp'] and out[0]['structureBrokeDown'] and out[0]['structureDirection']==-1 and out[0]['structureChoch']
 assert not out[1]['structureBrokeUp'] and not out[1]['structureBrokeDown']

def test_inducement_strict_origin_after_arm():
 m=mod('inducement_state');rows=[bar(i,internalPivotHigh=None,internalPivotLow=None,structureBrokeUp=i==0,structureBrokeDown=False)for i in range(5)]
 rows[3]['internalPivotLow']=96.;rows[4]['internalPivotLow']=96.
 out,_=m.scan_inducement_state(rows,{'pivotRightBars':3})
 assert not out[3]['inducementBullEvent'] and out[4]['inducementBullEvent'] and out[4]['inducementBullBar']==4

def test_pivot_range_overrides_same_bar_stretch():
 m=mod('dealing_range');out,_=m.scan_dealing_range([bar(0,structurePivotHigh=102.,structurePivotLow=98.),bar(1,structurePivotHigh=None,structurePivotLow=None)],{})
 assert(out[0]['dealingHigh'],out[0]['dealingLow'])==(102.,98.)
 assert(out[1]['dealingHigh'],out[1]['dealingLow'])==(105.,95.)

def test_volume_previous_average_and_null():
 m=mod('volume_presence');out,_=m.scan_volume_presence([bar(0,volume=10.,volumeAverage=100.),bar(1,volume=110.,volumeAverage=1.),bar(2,volume=None,volumeAverage=None)],{})
 assert out[0]['volumeEligible'] and not out[1]['volumeEligible'] and not out[2]['volumeEligible']

def pool(direction=1,source=2):
 d={'up':-1,'down':-1,'revUp':-1,'revDown':-1}
 for k in (('up','revUp')if direction>0 else('down','revDown')):d[k]=source;d[k+'Level']={'kind':'session'}
 return d

def confrow(i,**kw):
 r=bar(i,liquidityValue=pool(),internalHigh=104.,internalLow=96.,volumeEligible=True,structureDirection=-1,dealingZone=1)
 r.update(kw);return r

def test_confirmation_not_creation_bar_and_new_sweep_replaces():
 m=mod('pending_confirmation');out,_=m.scan_pending_confirmation([confrow(0),confrow(1,close=104.5),confrow(2,liquidityValue={k:-1 for k in('up','down','revUp','revDown')},close=105.5,high=106.)],{'mode':'internal_break'})
 assert out[0]['confirmation']['fired'] is None and out[1]['confirmation']['fired']is None
 assert out[2]['confirmation']['fired']['sweepBar']==1

def test_confirmation_invalidation_precedes_trigger_and_freezes_filters():
 m=mod('pending_confirmation');none={k:-1 for k in('up','down','revUp','revDown')}
 rows=[confrow(0),confrow(1,liquidityValue=none,close=104.5,low=94.)]
 out,_=m.scan_pending_confirmation(rows,{'mode':'internal_break'});assert out[1]['confirmation']['fired']is None
 rows[1]['low']=95.;rows[1]['volumeEligible']=False
 out,_=m.scan_pending_confirmation(rows,{'mode':'internal_break'});assert out[1]['confirmation']['fired']['volumeOk'] is True

def fired(channel,d=1,source=2):return {'schemaVersion':'sweepConfirmation.v1','channel':channel,'fired':{'direction':d,'source':source,'kind':'session','extreme':95.,'sweepBar':0,'sessionOk':True,'volumeOk':True,'trendOk':True,'zoneOk':True},'pending':None}
def arbrow(i,**kw):
 r=bar(i,trendConfirmation=fired('trend'),reversalConfirmation=fired('reversal'),structureDirection=1,ema200=99.,higherTimeframeDirection=1,atr=1.,inducementBullBar=None,inducementBearBar=None,volumeAboveThreshold=True)
 r.update(kw);return r

def test_hidden_trend_still_takes_shared_cooldown():
 m=mod('graded_signal_arbitration');out,_=m.scan_graded_signal_arbitration([arbrow(0),arbrow(1)],{'showTrend':False,'cooldownBars':0})
 assert out[0]['trendBuy'] and not out[0]['tradeBuy'] and not out[0]['reversalBuy']
 assert out[1]['trendBuy'] and not out[1]['reversalBuy']

def test_reversal_filter_captured_and_grade():
 m=mod('graded_signal_arbitration');r=arbrow(0);r['trendConfirmation']['fired']=None;r['reversalConfirmation']['fired']['trendOk']=False
 out,_=m.scan_graded_signal_arbitration([r],{})
 assert out[0]['signalEvidence']['reversalGrade']==0 and not out[0]['reversalBuy']

def trow(i,buy=False,**kw):
 r=bar(i,tradeBuy=buy,tradeSell=False,signalEvidence={'schemaVersion':'arbitratedSignal.v1','accepted':{'extreme':95.}},atr=1.)
 r.update(kw);return r

def test_target_all_hits_suppress_same_bar_stop_and_new_signal_processed_last():
 m=mod('hypothetical_targets');out,_=m.scan_hypothetical_targets([trow(0,True),trow(1,True,high=120.,low=90.)],{})
 assert out[1]['targetTouched'] and not out[1]['stopTouched'] and out[1]['hypotheticalTargetState']['live']
 assert out[1]['hypotheticalTargetState']['hits']==[False]*3
 assert out[1]['hypotheticalTargetState']['isFillEvidence']is False

def test_partial_target_and_stop_both_events():
 m=mod('hypothetical_targets');out,_=m.scan_hypothetical_targets([trow(0,True),trow(1,high=106.,low=90.)],{})
 assert out[1]['targetTouched'] and out[1]['stopTouched'] and not out[1]['hypotheticalTargetState']['live']

@pytest.mark.parametrize('name,rows',[('market_structure',[bar(i,structurePivotHigh=102. if i==0 else None,structurePivotLow=98. if i==0 else None)for i in range(8)]),('dealing_range',[bar(i,structurePivotHigh=None,structurePivotLow=None)for i in range(8)]),('volume_presence',[bar(i,volume=i,volumeAverage=3.)for i in range(8)]),('pending_confirmation',[confrow(i)for i in range(8)]),('graded_signal_arbitration',[arbrow(i)for i in range(8)]),('hypothetical_targets',[trow(i,i==0)for i in range(8)])])
def test_chunk_restart_json_atomic(name,rows):
 import json
 m=mod(name);fn=getattr(m,'scan_'+name);full,expected=fn(rows,{})
 a,cp=fn(rows[:3],{});saved=deepcopy(cp);b,end=fn(rows[3:],{},json.loads(json.dumps(cp)))
 assert a+b==full and end==expected and cp==saved
 with pytest.raises(ValueError):fn([rows[3],rows[3]],{},cp)
 assert cp==saved

def test_closed_alias_conflict_and_configuration():
 m=mod('market_structure');r=bar(0,structurePivotHigh=None,structurePivotLow=None,closed=False)
 with pytest.raises(ValueError):m.scan_market_structure([r],{})
 with pytest.raises(ValueError):m.scan_market_structure([] ,{'unknown':True})
