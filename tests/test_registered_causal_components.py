from datetime import datetime,timedelta,timezone
from copy import deepcopy
import json
import pytest
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY,KernelExecutionContext

def rows(n=8):
 t=datetime(2025,1,1,tzinfo=timezone.utc)
 return [dict(symbol='X',timeframe='5m',timestamp=(t+timedelta(minutes=5*i)).isoformat(),start=(t+timedelta(minutes=5*i)).isoformat(),end=(t+timedelta(minutes=5*(i+1))).isoformat(),open=4,close=4,high=5+i%3,low=2,volume=1,is_closed=True,periodIdentity=str(i//3),referenceValue=3) for i in range(n)]

def run(k,r,p,cp=None):return k.compute(KernelExecutionContext(r,{}, {},replay_state=cp),{'frame':r},p)

@pytest.mark.parametrize('name,version,p',[
 ('session_extrema','1.0.0',{'sessions':[{'name':'A','start':'00:00','end':'00:15','enabled':True}]}),
 ('period_extrema','1.0.0',{}),('pivot_high_low','2.0.0',{'leftBars':1,'rightBars':1}),('relative_comparison','1.0.0',{})])
def test_registered_chunk_and_json_restore(name,version,p):
 k=INDICATOR_REGISTRY.resolve(name,version);r=rows();full=run(k,r,p);cp={};a=run(k,r[:4],p,cp);cp=json.loads(json.dumps(cp));b=run(k,r[4:],p,cp)
 assert {key:a[key]+b[key] for key in full}==full
 original=deepcopy(cp);bad=rows()[4:];bad[-1]['is_closed']=False
 with pytest.raises(ValueError):run(k,bad,p,cp)
 assert cp==original

def test_exact_identity_and_event_alias():
 k=INDICATOR_REGISTRY.resolve('period_extrema','1.0.0');r=rows();e={'level':None,'originBarIndex':0,'side':1,'sourceClass':0,'kind':''}
 for x in r:x['upstream']=[e]
 cp={};o=run(k,r[:3],{'eventsField':'upstream'},cp)
 assert o['events'][0]==[e] and 'levelEvents' not in r[0]
 with pytest.raises(ValueError,match='identity'):run(k,r[3:],{'eventsField':''},cp)
 with pytest.raises(ValueError):INDICATOR_REGISTRY.resolve('period_extrema','latest')

def test_frame_anchor_and_parameters_not_expressions():
 k=INDICATOR_REGISTRY.resolve('relative_comparison','1.0.0');r=rows(1)
 with pytest.raises(ValueError):run(k,r,{'unknownFormula':'x'})
 wrong=deepcopy(r);wrong[0]['symbol']='Y'
 with pytest.raises(ValueError):k.compute(KernelExecutionContext(r,{},{}),{'frame':wrong},{})

def test_catalog_keeps_exact_versions_and_existing_top_level():
 c=INDICATOR_REGISTRY.catalog();v={x['version'] for x in c if x['name']=='pivot_high_low'}
 assert v=={'1.0.0','2.0.0'}
 for x in c:
  if x.get('requiresFixedOrigin'):assert x['preferredNodeType']=='feature.computation_transform'
