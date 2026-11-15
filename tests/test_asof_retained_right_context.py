from copy import deepcopy
import json
from ati_shared_sdk.common.strategy_semantics.asof_join import causal_asof_join
from ati_shared_sdk.common.workflow_runtime.asof_replay_context import join_with_replay_context

CONFIG={'version':'feature_asof_join.v1','direction':'backward','requireClosed':True,
        'allowExactMatches':False,'leftTime':'end','rightTime':'end','prefixByTimeframe':True}
def row(hour,value,available=None):
    out={'symbol':'TEST','timeframe':'1h','timestamp':f'2026-01-01T{hour:02}:00:00Z','end':f'2026-01-01T{hour:02}:00:00Z','value':value,'is_closed':True}
    if available is not None:out['availableAt']=f'2026-01-01T{available:02}:00:00Z'
    return out
def call(primary,context,state):
    return join_with_replay_context([primary],[context],config=CONFIG,required_primary_fields=frozenset(),
        context_count=0,retained_rows=1,replay_states=state,node_id='asof',join=causal_asof_join,retain_context=True)

def test_pending_availability_does_not_hide_older_match_or_block_newer_match():
    full=[row(1,10),row(2,20,20),row(3,30)]
    state={}
    for primary,context in [(row(3,0),full[:2]),(row(4,0),full[1:]),(row(21,0),full[-1:])]:
        actual=call(primary,context,state)
        assert actual==causal_asof_join([primary],[full],config=CONFIG)
        state=json.loads(json.dumps(state))
    assert len(state['asof']['contextRows'][0])==1

def test_pending_last_row_becomes_usable_after_restart_without_new_htf_bar():
    full=[row(1,10),row(2,20,20)]
    state={}
    for primary,context in [(row(3,0),full),(row(4,0),full[-1:]),(row(21,0),full[-1:])]:
        assert call(primary,context,state)==causal_asof_join([primary],[full],config=CONFIG)
        state=json.loads(json.dumps(state))
    assert len(state['asof']['contextRows'][0])==1

def test_revision_availability_and_exact_boundary_preserve_original_join():
    full=[row(1,10),row(2,20)];full[1]['revisionAvailableAt']='2026-01-01T20:00:00Z'
    state={}
    for primary in [row(2,0),row(3,0),row(20,0),row(21,0)]:
        assert call(primary,full,state)==causal_asof_join([primary],[full],config=CONFIG)
