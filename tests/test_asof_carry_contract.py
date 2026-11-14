import copy
import json
import pytest
from ati_shared_sdk.common.workflow_runtime.asof_replay_context import join_with_replay_context


def row(n):
    return dict(timestamp=n,symbol='TEST',timeframe='5m',close=float(n))


def invoke(primary, contexts, states, *, count=0, config=None, join=None):
    if join is None:
        def join(p, c, **kwargs):
            return [dict(x, right=c[0][-1]['value']) for x in p]
    return join_with_replay_context(primary, contexts, config=config or {'allowExactMatches':False},
        required_primary_fields=frozenset(), context_count=count,retained_rows=min(2,len(primary)),
        replay_states=states,node_id='asof',join=join)


def test_no_replay_is_ordinary_join():
    assert invoke([row(1)],[[{'value':5}]],None)==[dict(row(1),right=5)]


def test_json_carry_retains_only_prior_join_new_rows_join_normally():
    states={}
    invoke([row(1),row(2)],[[{'value':5}]],states)
    states=json.loads(json.dumps(states))
    output=invoke([row(2),row(3)],[[{'value':8}]],states,count=1)
    assert output==[dict(row(2),right=5),dict(row(3),right=8)]
    assert states['asof']['primaryRows']==[row(2),row(3)]
    assert invoke([row(2),row(3)],[[{'value':999}]],states,count=2)==output


@pytest.mark.parametrize('change',['config','primary','clock','schema'])
def test_changed_checkpoint_or_carried_primary_rejected_without_mutation(change):
    states={}
    invoke([row(1),row(2)],[[{'value':5}]],states)
    primary=[row(2),row(3)]
    config=None
    if change=='config': config={'allowExactMatches':True}
    if change=='primary': primary[0]['close']=99
    if change=='clock': states['asof']['joinedRows'][-1]['timestamp']=999
    if change=='schema': states['asof']['schemaVersion']='unknown'
    before=copy.deepcopy(states)
    with pytest.raises(ValueError): invoke(primary,[[{'value':8}]],states,count=1,config=config)
    assert states==before


def test_join_failure_does_not_commit():
    states={}
    invoke([row(1),row(2)],[[{'value':5}]],states)
    before=copy.deepcopy(states)
    def fail(*args,**kwargs): raise ValueError('causal_join_rejected')
    with pytest.raises(ValueError,match='causal_join_rejected'):
        invoke([row(2),row(3)],[[{'value':8}]],states,count=1,join=fail)
    assert states==before
