import pytest
from ati_shared_sdk.common.workflow_runtime.computation_executor import _source_replay_variables

def test_source_partition_clock_overrides_decision_clock_without_mutation():
 v={'symbol':'MAIN','timeframe':'5m','__replayIntervalSeconds__':300}
 got=_source_replay_variables([{'symbol':'CTX','timeframe':'1d'}],v)
 assert got['symbol']=='CTX' and got['timeframe']=='1d' and got['__replayIntervalSeconds__']==86400
 assert v=={'symbol':'MAIN','timeframe':'5m','__replayIntervalSeconds__':300}
 assert _source_replay_variables([{'symbol':'MAIN','timeframe':'5m'}],{})['__replayIntervalSeconds__']==300

@pytest.mark.parametrize('rows',[[{'symbol':'X','timeframe':'5m'},{'symbol':'X','timeframe':'1d'}],[{'symbol':'X','timeframe':'5m'},{'symbol':'Y','timeframe':'5m'}],[{'symbol':'X','timeframe':'5m'},{'symbol':'X'}]])
def test_mixed_partition_rejected(rows):
 with pytest.raises(ValueError,match='mixed_source_partition'):_source_replay_variables(rows,{})

def test_calendar_month_does_not_inherit_fixed_primary_clock():
 assert '__replayIntervalSeconds__' not in _source_replay_variables([{'symbol':'X','timeframe':'1M'}],{'__replayIntervalSeconds__':300})

def test_unchanged_context_requires_present_cursor_and_is_atomic():
 from copy import deepcopy
 from datetime import datetime,timedelta,timezone
 from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
 from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
 from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
 item=next(x['defaultInstance'] for x in INDICATOR_REGISTRY.catalog()if x['name']=='ema')
 config={'version':'indicator_pack.v3','computations':[item]};plan=ComputationCompiler().compile(config)
 t=datetime(2025,1,1,tzinfo=timezone.utc)
 rows=[dict(timestamp=(t+timedelta(days=i)).isoformat(),symbol='X',timeframe='1d',open=1,high=2,low=0,close=1,volume=1)for i in range(3)]
 ex=ComputationExecutor();cp={};kw=dict(variables={'timeframe':'5m'},node_config=config,replay_state=cp)
 ex.execute(plan,rows,**kw);old=deepcopy(cp)
 out=ex.execute(plan,rows,allow_context_only=True,**kw)
 assert out.feature_rows and cp==old
 for past in (rows[:-1],[]):
  with pytest.raises(ValueError):ex.execute(plan,past,allow_context_only=True,**kw)
  assert cp==old
