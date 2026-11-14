from copy import deepcopy
import json
import pytest
from ati_shared_sdk.common.workflow_runtime.asof_replay_context import join_with_replay_context

def join(primary,context,**kwargs):
 out=[]
 for row in primary:
  matches=[x for x in context[0] if x['timestamp']<row['timestamp']]
  out.append({**row,'ctx':matches[-1]['price']if matches else None})
 return out

def run(primary,context,state,*,count=0,retain=1,config=None):
 return join_with_replay_context(primary,[context],config=config or {'allowExactMatches':False},required_primary_fields=(),context_count=count,retained_rows=retain,replay_states=state,node_id='asof',join=join)

def p(t):return {'timestamp':t,'symbol':'X','timeframe':'5m','close':10}

def test_old_context_preserved_after_right_stream_advances_and_json_restart():
 state={};a=run([p(10)],[{'timestamp':9,'price':90},{'timestamp':10,'price':100}],state)
 assert a[0]['ctx']==90
 state=json.loads(json.dumps(state));b=run([p(10),p(11)],[{'timestamp':10,'price':100}],state,count=1)
 assert [x['ctx']for x in b]==[90,100]
 assert len(state['asof']['primaryRows'])==1

def test_exact_retention_not_fixed_two_rows():
 state={};primary=[p(i)for i in range(10,15)];a=run(primary,[{'timestamp':9,'price':90}],state,retain=5)
 b=run(primary+[p(15)],[{'timestamp':14,'price':140}],state,count=5,retain=5)
 assert b[:5]==a and b[-1]['ctx']==140

def test_changed_carried_primary_and_config_rejected_without_mutation():
 state={};run([p(10)],[{'timestamp':9,'price':90}],state);before=deepcopy(state)
 with pytest.raises(ValueError,match='mismatch'):run([{**p(10),'close':11}],[{'timestamp':10,'price':100}],state,count=1)
 assert state==before
 with pytest.raises(ValueError,match='checkpoint'):run([p(10)],[],state,count=1,config={'allowExactMatches':True})
 assert state==before

def test_legacy_snapshot_without_asof_entry_keeps_existing_join_behavior():
 state={};out=run([p(10),p(11)],[{'timestamp':9,'price':90}],state,count=1)
 assert [x['ctx']for x in out]==[90,90] and 'asof'in state
 assert run([p(10)],[{'timestamp':9,'price':90}],None)==[{**p(10),'ctx':90}]
