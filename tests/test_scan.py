import importlib.util
from pathlib import Path
from copy import deepcopy
import pytest
P=Path(__file__).parents[1]/'src/ati_shared_sdk/common/strategy_semantics/lifecycle_scan.py'
s=importlib.util.spec_from_file_location('scan_core',P);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
def bar(i):return dict(symbol='S',timeframe='5m',timestamp=f'2020-01-01T00:{i*5:02}:00+00:00',open=1.,high=2.,low=0.,close=1.,is_closed=True,barIndex=i)
def run(rows,cp=None):return m.scan(rows,{'x':1},name='test',initialize=lambda c:0,step=lambda s,r,i,c:(s+1,{'count':s+1}),checkpoint=cp)
def test_chunk_atomic():
 a,cp=run([bar(0)]);saved=deepcopy(cp)
 with pytest.raises(ValueError):run([bar(1),bar(1)],cp)
 assert cp==saved
 b,end=run([bar(1)],cp);full,expected=run([bar(0),bar(1)])
 assert a+b==full and end==expected
 def wrong():return m.scan([],{'x':2},name='test',initialize=None,step=None,checkpoint=cp)
 with pytest.raises(ValueError):wrong()
