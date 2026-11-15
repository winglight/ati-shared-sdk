from contextlib import contextmanager
from collections import defaultdict
from datetime import UTC, datetime, timedelta
import importlib.util
from pathlib import Path
from zoneinfo import ZoneInfo

import sys
import pytest
from ati_shared_sdk.common import prop_evaluation as actual
from ati_shared_sdk.common.prop_path_rows import normalized_path, day_blocks


@pytest.fixture(autouse=True)
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr('ati_shared_sdk.common.prop_path_rows._event_temp_root',lambda:str(tmp_path))
    return tmp_path


@pytest.fixture
def reference():
    spec=importlib.util.spec_from_file_location('ati_shared_sdk.common._prop_reference',actual.__file__)
    module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
    @contextmanager
    def old_normalized(source,normalize):yield normalize(source)
    def old_groups(path,session_date,timezone_name,reopen):
        result=defaultdict(list)
        for point in path:result[session_date(point['timestamp'],timezone_name,reopen)].append(point)
        return result
    @contextmanager
    def old_blocks(source,*,normalize,session_date,**kwargs):yield module._day_blocks(source,**kwargs)
    module.normalized_path=old_normalized;module.session_groups=old_groups;module.day_blocks=old_blocks
    return module


def rows(n=400):
    start=datetime(2025,1,1,tzinfo=UTC)
    return [{'timestamp':(start+timedelta(hours=i)).isoformat(),'equity':100000+(i%9-3)*17.25} for i in reversed(range(n))]


@pytest.mark.parametrize('n',[0,1,256,257,1000])
def test_account_report_exact(reference,n,disk):
    source=rows(n)
    if source:source.extend([source[0],{'timestamp':'invalid','equity':8}])
    kwargs=dict(risk_spec={},equity_path=source,initial_balance=100000)
    assert actual.evaluate_account_path(**kwargs)==reference.evaluate_account_path(**kwargs)
    assert not list(disk.iterdir())


@pytest.mark.parametrize('stress',[False,True])
def test_seeded_compliance_monte_carlo(reference,stress,disk):
    kwargs=dict(equity_path=rows(),initial_balance=100000,risk_spec={},iteration_count=15,seed=984,horizon_sessions=5,include_stress_scenarios=stress)
    assert actual.run_prop_compliance_monte_carlo(**kwargs)==reference.run_prop_compliance_monte_carlo(**kwargs)
    assert not list(disk.iterdir())


def test_seeded_program_monte_carlo(reference,disk):
    kwargs=dict(equity_path=rows(),initial_balance=100000,program_config={'schemaVersion':'topstep.lifecycle.v1','horizonSessions':10},iteration_count=4,seed=12)
    assert actual.run_prop_program_lifecycle_monte_carlo(**kwargs)==reference.run_prop_program_lifecycle_monte_carlo(**kwargs)
    assert not list(disk.iterdir())


def test_normalization_stable_order_offsets_duplicates_and_zone_fallback(disk):
    source=rows()
    source.extend([{'timestamp':'2025-01-01T01:00:00+01:00','equity':7},{'timestamp':'2025-01-01T00:00:00Z','equity':8}])
    with normalized_path(source,actual._normalize_path) as result:assert list(result)==actual._normalize_path(source)
    zone=ZoneInfo('America/New_York')
    source.extend([{'timestamp':datetime(2025,11,2,1,30,tzinfo=zone,fold=1),'equity':4},{'timestamp':datetime(2025,11,2,1,30,tzinfo=zone,fold=0),'equity':3}])
    with normalized_path(source,actual._normalize_path) as result:assert list(result)==actual._normalize_path(source)
    assert not list(disk.iterdir())


@pytest.mark.parametrize('reopen,zone',[('bad','America/Chicago'),('17:00','Not/A_Zone')])
def test_error_and_cleanup(reference,reopen,zone,disk):
    errors=[]
    for module in (actual,reference):
        try:module.evaluate_account_path(risk_spec={},equity_path=rows(),initial_balance=100000,session_reopen_time=reopen,timezone_name=zone)
        except Exception as error:errors.append((type(error),str(error)))
    assert len(errors)==2 and errors[0]==errors[1]
    assert not list(disk.iterdir())


def test_interrupt_and_closed_view(disk):
    with pytest.raises(KeyboardInterrupt):
        with normalized_path(rows(),actual._normalize_path) as result:raise KeyboardInterrupt()
    assert not list(disk.iterdir())
    with normalized_path(rows(),actual._normalize_path) as result:assert result[-1]
    with pytest.raises(Exception):list(result)


def test_risk_rules_and_nonzero_mc(reference):
    risk={'rules':{'account':[
        {'ruleId':'floor','type':'equity_floor','params':{'amount':40,'upperLock':100010}},
        {'ruleId':'daily','type':'period_loss_limit','params':{'window':'trading_session','amount':30}},
        {'ruleId':'profit','type':'period_profit_objective','params':{'amount':200}},
        {'ruleId':'ratio','type':'best_period_ratio','params':{'maxRatio':.5}},
    ]}}
    kwargs=dict(risk_spec=risk,equity_path=rows(),initial_balance=100000)
    assert actual.evaluate_account_path(**kwargs)==reference.evaluate_account_path(**kwargs)
    kwargs.update(iteration_count=21,seed=17,horizon_sessions=8)
    new=actual.run_prop_compliance_monte_carlo(**kwargs)
    assert new['status']=='completed'
    assert new==reference.run_prop_compliance_monte_carlo(**kwargs)


def test_unsized_iterable_legacy_compatibility(reference):
    source=rows(300)
    kwargs=dict(risk_spec={},initial_balance=100000)
    assert actual.evaluate_account_path(equity_path=iter(source),**kwargs)==reference.evaluate_account_path(equity_path=iter(source),**kwargs)


def test_normalized_auxiliary_memory(disk):
    import tracemalloc
    peaks=[]
    for count in (1000,20000):
        def source():
            for i in range(count):yield {'timestamp':'2025-01-01T00:00:00Z','equity':float(i)}
        tracemalloc.start()
        with normalized_path(source(),actual._normalize_path) as normalized:
            assert len(normalized)==count
            assert sum(1 for _ in normalized)==count
        peaks.append(tracemalloc.get_traced_memory()[1]);tracemalloc.stop()
    assert peaks[1]<peaks[0]+250000
    assert not list(disk.iterdir())


@pytest.mark.parametrize('reopen',['bad','17:00:01'])
@pytest.mark.parametrize('method',['run_prop_compliance_monte_carlo','run_prop_program_lifecycle_monte_carlo'])
def test_monte_carlo_reopen_error_compatibility(reference,reopen,method,disk):
    errors=[]
    kwargs=dict(equity_path=rows(),initial_balance=100000,session_reopen_time=reopen,iteration_count=1)
    if method=='run_prop_compliance_monte_carlo':kwargs['risk_spec']={}
    else:kwargs['program_config']={}
    for module in (actual,reference):
        try:getattr(module,method)(**kwargs)
        except Exception as error:errors.append((type(error),str(error)))
    assert len(errors)==2 and errors[0]==errors[1]
    assert not list(disk.iterdir())
