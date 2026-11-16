from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels.pine_atr import KERNEL as ATR
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.obv import KERNEL as OBV
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.feature_config_registry import get_computation_catalog
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
from ati_shared_sdk.common.strategy_semantics.indicators import atr_series


def rows():
    start=datetime(2026,10,30,20,tzinfo=timezone.utc)
    return [dict(symbol='MNQ',timeframe='5m',timestamp=(start+timedelta(minutes=5*i,days=3 if i>=3 else 0)).isoformat(),
                 open=c,high=c+1,low=c-1,close=c,volume=10+i,is_closed=True)
            for i,c in enumerate([10,10,11,30,28,28,29,31])]


def run(kernel, rs, state=None,length=3):
    inputs={k:[r[k] for r in rs] for k in ('high','low','close','timestamp')} if kernel is ATR else {
        'source':[r['close'] for r in rs],'volume':[r['volume'] for r in rs],'timestamp':[r['timestamp'] for r in rs]}
    return kernel.compute(KernelExecutionContext(rs,{}, {},replay_state=state),inputs,{'length':length} if kernel is ATR else {})['value']


def test_atr_preserves_gap_and_legacy_does_not_change():
    rs=rows();v=run(ATR,rs)
    assert v[:3]==[None,None,2.0]
    assert v[3]==pytest.approx((20+2*2)/3)
    legacy=atr_series([r['high'] for r in rs],[r['low'] for r in rs],[r['close'] for r in rs],3,timestamps=[r['timestamp'] for r in rs])
    assert legacy[3]==2.0


def test_obv_zero_origin_equal_close_and_gap():
    assert run(OBV,rows())==[0,0,12,25,11,11,27,44]


@pytest.mark.parametrize('kernel',[ATR,OBV])
@pytest.mark.parametrize('split',range(1,8))
def test_all_seed_and_gap_splits_match_restored_batch(kernel,split):
    rs=rows();state={};a=run(kernel,rs[:split],state)
    restored=json.loads(json.dumps(state));b=run(kernel,rs[split:],restored)
    assert a+b==run(kernel,rs)
    assert len(json.dumps(restored))<1500


@pytest.mark.parametrize('kernel',[ATR,OBV])
@pytest.mark.parametrize('problem',['nan','open','duplicate','reversed','scope','clock'])
def test_invalid_chunk_does_not_advance_checkpoint(kernel,problem):
    rs=rows();state={};run(kernel,rs[:3],state);before=deepcopy(state);bad=deepcopy(rs[3:5])
    if problem=='nan':bad[-1]['close']=float('nan')
    elif problem=='open':bad[-1]['is_closed']=False
    elif problem=='duplicate':bad[-1]['timestamp']=bad[0]['timestamp']
    elif problem=='reversed':bad.reverse()
    elif problem=='scope':bad[-1]['symbol']='ES'
    elif problem=='clock':bad[0]['timestamp']='2026-10-01T00:00:00Z'
    with pytest.raises(ValueError):run(kernel,bad,state)
    assert state==before


@pytest.mark.parametrize('kernel',[ATR,OBV])
def test_checkpoint_parameter_or_partition_tamper_rejected(kernel):
    state={};run(kernel,rows()[:3],state)
    if kernel is ATR:state['snapshot']['length']=4
    else:state['partition']=['ES','5m']
    with pytest.raises(ValueError):run(kernel,rows()[3:],state)


@pytest.mark.parametrize('node_type,version', [('feature.indicator_pack','indicator_pack.v3'),
                                              ('feature.computation_transform','computation_transform.v1')])
def test_registered_catalog_and_actual_computation_replay(node_type,version):
    items={x['name']:x for x in get_computation_catalog()['items']}
    cfg={'version':version,'computations':[deepcopy(items[k]['defaultInstancesByNodeType'][node_type]) for k in ('pine_atr','obv')]}
    cfg['computations'][0]['parameters']['length']=3
    assert all(items[k]['requiresFixedOrigin'] is True for k in ('pine_atr','obv'))
    plan=ComputationCompiler().compile(cfg);assert supports_computation_replay(plan)
    exe=ComputationExecutor();rs=rows();state={}
    full=exe.execute(plan,rs,variables={},node_config=cfg)
    first=exe.execute(plan,rs[:2],variables={},node_config=cfg,replay_state=state)
    second=exe.execute(plan,rs[2:],variables={},node_config=cfg,replay_state=state)
    # Executor returns a bounded overlapping context suffix for downstream windows.
    observed={r['timestamp']:(r['pineAtr14'],r['obv']) for r in (*first.feature_rows,*second.feature_rows)}
    assert {r['timestamp']:(r['pineAtr14'],r['obv']) for r in full.feature_rows}==observed
    assert second.feature_rows[0]['timestamp']==first.feature_rows[-1]['timestamp']
    assert (second.feature_rows[0]['pineAtr14'],second.feature_rows[0]['obv'])==(first.feature_rows[-1]['pineAtr14'],first.feature_rows[-1]['obv'])


def test_dst_fold_uses_utc_order_without_calendar():
    rs=rows()[:3]
    for r,t in zip(rs,['2026-11-01T01:55:00-04:00','2026-11-01T01:00:00-05:00','2026-11-01T01:05:00-05:00']):r['timestamp']=t
    assert run(ATR,rs)[-1]==2
    assert run(OBV,rs)==[0,0,12]


@pytest.mark.parametrize('kernel',[ATR,OBV])
def test_empty_chunk_preserves_checkpoint(kernel):
    state={};run(kernel,rows()[:3],state);before=deepcopy(state)
    assert run(kernel,[],state)==[] and state==before


@pytest.mark.parametrize('bad',[None,True,float('nan'),float('inf'),-1])
def test_obv_rejects_missing_or_invalid_volume(bad):
    rs=rows();rs[1]['volume']=bad
    with pytest.raises(ValueError):run(OBV,rs)


@pytest.mark.parametrize('bad',[None,True,float('nan'),float('inf')])
def test_pine_atr_rejects_invalid_ohlc(bad):
    rs=rows();rs[1]['high']=bad
    with pytest.raises(ValueError):run(ATR,rs)


def test_decimal_string_inputs_match_numeric_inputs():
    rs=rows();converted=deepcopy(rs)
    for r in converted:
        for k in ('high','low','close','volume'):r[k]=str(r[k])
    assert run(ATR,converted)==run(ATR,rs)
    assert run(OBV,converted)==run(OBV,rs)


@pytest.mark.parametrize('length',[True,0,-1,2.5,'14'])
def test_pine_atr_length_is_strict_positive_integer(length):
    with pytest.raises(ValueError):run(ATR,rows(),length=length)
