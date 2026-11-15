from copy import deepcopy
from datetime import datetime,timedelta,UTC
import json,math
import pytest
from ati_shared_sdk.common.strategy_semantics.rolling_statistics import session_time_quantile
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor

@pytest.mark.parametrize('timezone,start',[
    ('America/New_York','2026-10-25T00:00:00+00:00'),
    ('America/New_York','2026-03-01T00:00:00+00:00'),
    ('Pacific/Kwajalein','1969-09-25T00:00:00+00:00'),
    ('Pacific/Apia','2011-12-25T00:00:00+00:00'),
    ('America/Anchorage','1867-10-15T00:00:00+00:00'),
])
@pytest.mark.parametrize('include',[False,True])
@pytest.mark.parametrize('sessions',[1,3])
def test_scalar_semantics_across_dst_dateline_and_bounded_json_state(timezone,start,include,sessions):
    origin=datetime.fromisoformat(start)
    stamps=[origin+timedelta(minutes=30*i) for i in range(48*16)]
    rows=[{'timestamp':stamp.isoformat()} for stamp in stamps]
    values=[None if i%17==0 else -0.0 if i%31==0 else math.sin(i*.17)*10 for i in range(len(rows))]
    options=dict(sessions=sessions,minimum_periods=1,include_current=include,quantile=.37,
        session_timezone=timezone,bucket_minutes=60)
    expected=session_time_quantile(values,rows,**options);actual=[];state={}
    for a in range(0,len(rows),37):
        actual.extend(session_time_quantile(values[a:a+37],rows[a:a+37],state=state,**options))
        state=json.loads(json.dumps(state,allow_nan=False))
        assert len(state['buckets'])<=24
        assert all(len(items)<=sessions for items in state['buckets'].values())
        before=deepcopy(state);assert session_time_quantile([],[],state=state,**options)==[];assert state==before
    assert actual==expected
    before=deepcopy(state)
    with pytest.raises(ValueError,match='source_order'):
        session_time_quantile([1.],rows[:1],state=state,**options)
    assert state==before


def test_identity_corruption_and_midpage_failure_are_atomic():
    options=dict(sessions=2,minimum_periods=1,include_current=False,quantile=.5,
        session_timezone='UTC',bucket_minutes=60)
    rows=[{'timestamp':f'2026-01-0{i+1}T12:00:00+00:00'} for i in range(5)];state={}
    session_time_quantile([1.,2.,3.],rows[:3],state=state,**options);before=deepcopy(state)
    with pytest.raises((ValueError,TypeError)):session_time_quantile([4.,object()],rows[3:],state=state,**options)
    assert state==before
    with pytest.raises(ValueError,match='identity'):
        session_time_quantile([4.],rows[3:4],state=state,**{**options,'quantile':.9})
    assert state==before
    state['buckets']['12'][0][2]='2030-01-01T12:00:00+00:00';bad=deepcopy(state)
    with pytest.raises(ValueError,match='state_invalid'):session_time_quantile([4.],rows[3:4],state=state,**options)
    assert state==bad


@pytest.mark.parametrize('include',[False,True])
@pytest.mark.asyncio
async def test_session_quantile_real_engine_pages_and_json_restart(include):
    from test_ordered_mtf_signal_pages import fixture, VARIABLES, OPTIONS
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, _extract_signal_rows
    from ati_shared_sdk.common.workflow_runtime.workflow_replay_plan import compile_workflow_replay_plan
    from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
    w,data,_=fixture(600);raw=w.model_dump(mode='json',by_alias=True)
    keep={'bars','boundary','decision','output'}
    raw['nodes']=[n for n in raw['nodes'] if n['nodeId'] in keep]
    raw['edges']=[e for e in raw['edges'] if e['fromNodeId'] in keep and e['toNodeId'] in keep]
    raw['edges'].append({'fromNodeId':'boundary','toNodeId':'decision','fromPath':'$','toInputKey':'features','toInputAlias':'main'})
    item=deepcopy(INDICATOR_REGISTRY.resolve('session_time_quantile','1.0.0').definition.default_instance())
    item['parameters'].update(window={'type':'session_time','sessions':2,'sessionTimezone':'America/New_York','bucketMinutes':5},minimumPeriods=1,includeCurrent=include)
    item['outputs']={'value':'statistic'}
    next(n for n in raw['nodes'] if n['nodeId']=='boundary')['config']={'version':'indicator_pack.v3','computations':[item]}
    decision=next(n for n in raw['nodes'] if n['nodeId']=='decision')
    decision['config']['featureSets'][0]['entryRules']=[{'id':'buy','enabled':True,'side':'long','operator':'gte',
        'left':{'type':'feature','ref':'close'},'right':{'type':'feature','ref':'statistic'}}]
    w=StrategyStudioWorkflowDefinition.model_validate(raw)
    plan=compile_workflow_replay_plan(w);assert plan.pageable and plan.signal_output_supported
    inputs={'bars':{'bars':data}};engine=StrategyStudioWorkflowEngine()
    full=await engine.run(w,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    owner=FeatureCheckpointReplay(w,'finite');bag={};actual=[]
    for a,b in [(0,303),(303,600)]:
        out=await owner.run_signal_pages(engine,w,inputs=inputs,variables=VARIABLES,primary_bars=data[a:b],
            source_identity='finite',page_size=17,computation_replay_states=bag,**OPTIONS)
        assert out.status=='completed',out.error
        actual.extend(_extract_signal_rows(out.output))
        saved=json.loads(json.dumps(owner.export_state(bag)))
        owner=FeatureCheckpointReplay(w,'finite');bag=owner.restore_state(saved)
    assert actual==_extract_signal_rows(full.output)
    assert any(row.get('signal') for row in actual) or actual


@pytest.mark.parametrize('include',[False,True])
def test_noncontiguous_repeated_local_date_retains_distinct_entries(include):
    origin=datetime(1867,10,17,tzinfo=UTC)
    rows=[{'timestamp':(origin+timedelta(hours=i)).isoformat()} for i in range(100)]
    values=list(map(float,range(100)))
    options=dict(sessions=3,minimum_periods=1,include_current=include,quantile=.5,
                 session_timezone='America/Anchorage',bucket_minutes=1440)
    expected=session_time_quantile(values,rows,**options);actual=[];state={}
    for i in range(100):
        actual.extend(session_time_quantile(values[i:i+1],rows[i:i+1],state=state,**options))
        state=json.loads(json.dumps(state,allow_nan=False))
        assert all(len(entries)<=3 for entries in state['buckets'].values())
    assert actual==expected
