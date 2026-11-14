from copy import deepcopy
from datetime import datetime,timedelta,timezone
import pytest
from test_tradeiq_graph_engine import raw_inputs
from observed_period_graph_fixture import observed_period_graph
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def fixture(n=700):
 rows=raw_inputs(n)
 for row in rows:
  for key in ('syntheticDayIdentity','syntheticWeekIdentity','higherTimeframeDirection','atr','volumeAverage','ema200'):row.pop(key)
 start=datetime(2019,10,20,tzinfo=timezone.utc);daily=[]
 for i in range(90):
  t=start+timedelta(days=i);c=100.+i*.5
  daily.append(dict(symbol='TEST',timeframe='1d',start=t.isoformat(),end=(t+timedelta(days=1)).isoformat(),timestamp=(t+timedelta(days=1)).isoformat(),open=c-.2,high=c+1,low=c-1,close=c,volume=1000.,is_closed=True))
 return rows,daily

@pytest.mark.asyncio
async def test_actual_graph_no_period_identity_no_provider_gate_no_future_leak():
 rows,daily=fixture();g=observed_period_graph();before=deepcopy(rows)
 result=await StrategyStudioWorkflowEngine().run(g,inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}},variables={'runtimeMode':'backtest'})
 assert result.status=='completed',(result.error,[(n.node_id,n.error)for n in result.node_runs if n.error])
 out=result.output['data']['featureRows'];assert len(out)==len(rows)
 assert rows==before
 for row in out:
  for key in ('dayGrouping','weekGrouping'):
   assert row[key]['basis']=='input_bar_time' and not row[key]['isSourceProvidedIdentity']
  assert 'syntheticDayIdentity'not in row and 'syntheticWeekIdentity'not in row
 assert len({r['dayGrouping']['groupKey']for r in out})>=3
 changed=deepcopy(daily)
 for d in changed:
  if datetime.fromisoformat(d['end'])>datetime.fromisoformat(rows[-1]['end']):
   for key in ('open','high','low','close'):d[key]*=10
 again=await StrategyStudioWorkflowEngine().run(g,inputs={'bars':{'bars':rows},'daily_bars':{'bars':changed}},variables={'runtimeMode':'backtest'})
 assert again.status=='completed',again.error
 assert again.output['data']['featureRows']==out
