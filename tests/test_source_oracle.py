from test_components import mod,bar
from pathlib import Path
import importlib.util,random,sys
p=Path(__file__).parent/'tradeiq_source_reference.py';s=importlib.util.spec_from_file_location('pine_reference',p);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)

def inputs(n=1500):
 rng=random.Random(772);rows=[];price=100.
 for i in range(n):
  o=price;c=max(1.,o+rng.uniform(-2.8,2.8));h=max(o,c)+rng.uniform(.01,2.);l=min(o,c)-rng.uniform(.01,2.);price=c
  pool={k:-1 for k in('up','down','revUp','revDown')}
  for a,b in [('up','revUp'),('down','revDown')]:
   if rng.random()<.18:
    source=rng.randrange(4);pool[a]=source;pool[a+'Level']={'kind':'S'+str(source)}
    if source:pool[b]=source;pool[b+'Level']={'kind':'S'+str(source)}
  r=bar(i,open=o,high=h,low=l,close=c,atr=None if i<13 else 2.,volume=rng.choice([None,0.,50.,150.,300.]),volumeAverage=None if i<20 else 100.,ema200=c-1.,higherTimeframeDirection=1 if i%70<35 else -1,liquidityValue=pool,structurePivotHigh=c+rng.uniform(-2,2)if i%19==0 else None,structurePivotLow=c+rng.uniform(-2,2)if i%23==0 else None,internalPivotHigh=c+1. if i%7==0 else None,internalPivotLow=c-1. if i%11==0 else None)
  rows.append(r)
 return rows

def pipeline(rows,mode='close_back',rev_mode='internal_break',states=None):
 state={}if states is None else dict(states)
 for name in('market_structure','dealing_range','inducement_state','volume_presence'):
  rows,state[name]=getattr(mod(name),'scan_'+name)(rows,{},state.get(name))
 for channel,cm in [('trend',mode),('reversal',rev_mode)]:
  key='confirmation_'+channel
  rows,state[key]=mod('pending_confirmation').scan_pending_confirmation(rows,{'channel':channel,'mode':cm,'windowBars':5 if channel=='trend'else 10,'againstStructure':channel=='reversal','requireZone':channel=='reversal'},state.get(key))
  for r in rows:r[channel+'Confirmation']=r.pop('confirmation')
 for name in('graded_signal_arbitration','hypothetical_targets'):
  rows,state[name]=getattr(mod(name),'scan_'+name)(rows,{},state.get(name))
 return rows,state

def test_original_pine_1500_bar_independent_reference():
 rows=inputs();out,_=pipeline(rows);ref=m.SourceReference();counts=[0,0]
 for i,(r,actual)in enumerate(zip(rows,out)):
  expected=ref.run(r,i)
  for k,v in expected.items():
   if k=='targetState':assert {x:actual['hypotheticalTargetState'][x]for x in v}==v,(i,k)
   elif k in('trendGrade','reversalGrade'):assert actual['signalEvidence'][k]==v,(i,k)
   else:assert actual[k]==v,(i,k,actual[k],v)
  counts[0]+=actual['tradeBuy'];counts[1]+=actual['tradeSell']
 assert min(counts)>0

def test_original_confirmation_modes_and_restart():
 import json
 rows=inputs(300)
 for mode,original in [('close_back','Close back inside'),('next_close','Next candle confirms'),('internal_break','Internal CHoCH')]:
  out,end=pipeline(rows,mode,mode);ref=m.SourceReference(trend_mode=original,rev_mode=original)
  for i,(r,a)in enumerate(zip(rows,out)):
   e=ref.run(r,i)
   for k in('tradeBuy','tradeSell','trendBuy','trendSell','reversalBuy','reversalSell','targetTouched','stopTouched'):assert a[k]==e[k],(mode,i,k)
  all_rows=[];cp=None
  for start in range(0,len(rows),37):
   chunk,cp=pipeline(rows[start:start+37],mode,mode,cp);all_rows+=chunk;cp=json.loads(json.dumps(cp))
  assert all_rows==out and cp==end
