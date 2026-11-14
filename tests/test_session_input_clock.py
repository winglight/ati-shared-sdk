from copy import deepcopy
import json
import pytest
from test_extrema import rows
from ati_shared_sdk.common.strategy_semantics.level_events import scan_session_extrema

CFG={'timezone':'America/New_York','sessions':[{'name':'A','start':'01:00','end':'02:00','enabled':True}]}
FIELDS=('sessionValue','anySessOn','anyIn','in2or3or4','levelEvents')

@pytest.mark.parametrize('drop',[('start',),('end',),('start','end')])
@pytest.mark.parametrize('start',['2026-11-01T05:00:00+00:00','2026-03-08T06:00:00+00:00'])
def test_native_open_timestamp_matches_explicit_intervals_and_restart(drop,start):
 explicit=rows(9,start,30);native=deepcopy(explicit)
 for r in native:
  for k in drop:del r[k]
 original=deepcopy(native); expected,state=scan_session_extrema(explicit,CFG)
 got,cp=scan_session_extrema(native,CFG)
 assert cp==state and native==original
 for a,b in zip(got,expected):
  assert {k:a[k]for k in FIELDS}=={k:b[k]for k in FIELDS}
  for k in drop:assert k not in a
 a,checkpoint=scan_session_extrema(native[:4],CFG)
 b,end=scan_session_extrema(native[4:],CFG,json.loads(json.dumps(checkpoint)))
 assert a+b==got and end==cp


def test_explicit_start_is_not_reinterpreted_when_timestamp_is_end_clock():
 r=rows(1,'2026-11-01T05:30:00+00:00',30)
 r[0]['timestamp']=r[0]['end']
 out,_=scan_session_extrema(r,CFG)
 assert out[0]['anyIn'] is True
 assert out[0]['start']==r[0]['start']

@pytest.mark.parametrize('tf',['auto','1M','0m','tick'])
def test_missing_end_never_guesses_interval(tf):
 r=rows(1);r[0].pop('end');r[0]['timeframe']=tf
 with pytest.raises(ValueError):scan_session_extrema(r,CFG)


def test_bad_explicit_interval_fails_without_checkpoint_mutation():
 r=rows(3);_,cp=scan_session_extrema(r[:1],CFG);old=deepcopy(cp)
 r[1]['end']=r[1]['start']
 with pytest.raises(ValueError):scan_session_extrema(r[1:],CFG,cp)
 assert cp==old
