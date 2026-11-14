from copy import deepcopy
from datetime import datetime, UTC, timedelta
import math

import pytest

from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.strategy_semantics.regime_indicators import REGIME_NAMES
from ati_shared_sdk.common.strategy_semantics.indicators import ema_series, atr_series


def rows(count=350):
    start = datetime(2026, 1, 2, tzinfo=UTC)
    output = []
    for i in range(count):
        end = start + timedelta(minutes=i + 1 + (45 if i >= 160 else 0))
        price = 100 + math.sin(i * .37) * 5 + i * .01
        output.append(dict(timestamp=end.isoformat(), end=end.isoformat(), availableAt=end.isoformat(),
            symbol="TEST", contract="FIXTURE", timeframe="1m", sessionId="2026-01-02",
            sequence=i, is_closed=True, open=price, high=price+2, low=price-1,
            close=price, volume=1))
    if count > 155:
        output[155]["close"] = None
    if count > 170:
        output[170]["is_closed"] = False
    return output


def config(regime=False):
    if regime:
        items = [deepcopy(INDICATOR_REGISTRY.resolve(name, "1.0.0").definition.default_instance()) for name in REGIME_NAMES]
        for item in items:
            item["parameters"]["lagBars"] = 2
            item["parameters"]["sessionBoundary"] = "carry"
        return {"version":"indicator_pack.v3", "computations":items}
    return {"version":"indicator_pack.v2", "features":[
        {"type":"ema", "params":{"length":50}, "outputs":["ema50"]},
        {"type":"atr", "params":{"length":14}, "outputs":["atr14"]}],
        "derivedFeatures":{"cross":"close > ema50 and close[-1] <= ema50[-1]"}}


@pytest.mark.parametrize("regime", [False, True])
def test_chunked_native_features_match_full_prefix_at_every_row(regime):
    cfg=config(regime); plan=ComputationCompiler().compile(cfg); data=rows()
    variables={"symbol":"TEST", "timeframe":"1m", "__replayIntervalSeconds__":60}
    executor=ComputationExecutor()
    expected=executor.execute(plan,data,variables=variables,node_config=cfg).feature_rows
    state={};actual=[]
    for start,end in [(0,1),(1,13),(13,120),(120,159),(159,171),(171,349),(349,350)]:
        result=executor.execute(plan,data[max(0,start-10):end],variables=variables,node_config=cfg,replay_state=state)
        actual.extend(result.feature_rows[-(end-start):])
        assert len(state["previous_rows"]) <= 1
    assert tuple(actual) == expected
    assert state["count"] == len(data)


def test_native_recursive_indicators_keep_seed_and_gap_semantics():
    data=rows();closes=[row['close'] for row in data]
    highs=[row['high'] for row in data];lows=[row['low'] for row in data]
    times=[row['timestamp'] for row in data]
    ema_expected=ema_series(closes,50)
    atr_expected=atr_series(highs,lows,closes,14,timestamps=times)
    ema_state={};atr_state={};ema=[];atr=[]
    for a,b in [(0,1),(1,13),(13,14),(14,160),(160,len(data))]:
        ema += ema_series(closes[a:b],50,state=ema_state)
        atr += atr_series(highs[a:b],lows[a:b],closes[a:b],14,timestamps=times[a:b],interval_seconds=60,state=atr_state)
    assert ema == ema_expected
    assert atr == atr_expected
    assert len(atr_state['seed']) <= 14


def test_failed_kernel_does_not_mutate_committed_nested_checkpoint(monkeypatch):
    cfg = config()
    plan = ComputationCompiler().compile(cfg)
    executor = ComputationExecutor()
    data = rows(20)
    variables = {'symbol': 'TEST', 'timeframe': '1m', '__replayIntervalSeconds__': 60}
    state = {}
    executor.execute(plan, data[:15], variables=variables, node_config=cfg, replay_state=state)
    original = executor._kind_executors['indicator']
    before = deepcopy(state)

    def fail_after_advancing(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('kernel failed after advancing')

    monkeypatch.setitem(executor._kind_executors, 'indicator', fail_after_advancing)
    with pytest.raises(RuntimeError, match='kernel failed after advancing'):
        executor.execute(plan, data[15:], variables=variables, node_config=cfg, replay_state=state)
    assert state == before


def test_replay_rejects_changed_plan_disorder_and_repeated_page():
    cfg=config();plan=ComputationCompiler().compile(cfg);executor=ComputationExecutor();data=rows(20)
    state={};variables={"symbol":"TEST","timeframe":"1m","__replayIntervalSeconds__":60}
    executor.execute(plan,data[:15],variables=variables,node_config=cfg,replay_state=state)
    with pytest.raises(ValueError,match='page_not_advanced'):
        executor.execute(plan,data[:15],variables=variables,node_config=cfg,replay_state=state)
    with pytest.raises(ValueError,match='source_order_invalid'):
        executor.execute(plan,list(reversed(data[15:])),variables=variables,node_config=cfg,replay_state=state)
    for field, value in [('symbol', 'OTHER'), ('timeframe', '5m')]:
        changed_source = [{**row, field: value} for row in data[15:]]
        before = deepcopy(state)
        with pytest.raises(ValueError, match='source_changed'):
            executor.execute(plan,changed_source,variables=variables,node_config=cfg,replay_state=state)
        assert state == before
    changed=deepcopy(cfg);changed['features'][0]['params']['length']=20
    with pytest.raises(ValueError,match='plan_changed'):
        executor.execute(ComputationCompiler().compile(changed),data[15:],variables=variables,node_config=changed,replay_state=state)


def test_replay_rejects_atr_clock_that_changes_full_prefix_gap_semantics():
    cfg = config()
    plan = ComputationCompiler().compile(cfg)
    data = rows(20)
    for index, row in enumerate(data):
        row['timestamp'] = (datetime(2026, 1, 2, tzinfo=UTC) + timedelta(minutes=index * 5)).isoformat()
    with pytest.raises(ValueError, match='atr_interval_unproven'):
        ComputationExecutor().execute(plan, data, variables={'__replayIntervalSeconds__': 60},
                                      node_config=cfg, replay_state={})


@pytest.mark.parametrize('expression',['highest(high, 64)[-2]', 'rolling_mean(close, 100)', 'close[1]','close[-100]','close[-length]'])
def test_nonlocal_formulas_do_not_opt_in(expression):
    cfg=config();cfg['derivedFeatures']={'value':expression}
    try:
        plan=ComputationCompiler().compile(cfg)
    except ValueError:
        return
    assert not supports_computation_replay(plan)


@pytest.mark.parametrize('version', ['indicator_pack.v2', 'indicator_pack.v3'])
def test_fixed_rolling_windows_and_lags_match_full_prefix(version):
    cfg = config()
    cfg['derivedFeatures'] = {'high7': 'highest(high, 7)', 'low7': 'lowest(low, 7)',
        'relativeVolume': 'volume / rolling_mean(volume, 20)[-1]',
        'previousRange': 'highest(high, 7)[-2] - lowest(low, 7)[-1]'}
    if version.endswith('v3'):
        from ati_shared_sdk.common.workflow_runtime.computation_migrations import migrate_indicator_pack_v2_to_v3
        cfg = migrate_indicator_pack_v2_to_v3(cfg)
    plan = ComputationCompiler().compile(cfg)
    assert supports_computation_replay(plan)
    executor = ComputationExecutor(); data = rows()
    variables = {'symbol': 'TEST', 'timeframe': '1m', '__replayIntervalSeconds__': 60}
    expected = executor.execute(plan, data, variables=variables, node_config=cfg).feature_rows
    state = {}; actual = []
    for start, end in [(0, 1), (1, 13), (13, 20), (20, 159), (159, 171), (171, 350)]:
        result = executor.execute(plan, data[max(0, start-10):end], variables=variables,
                                  node_config=cfg, replay_state=state)
        actual.extend(result.feature_rows[-(end-start):])
        assert len(state['previous_rows']) <= 20
    assert tuple(actual) == expected


def test_macd_and_lagged_crossovers_preserve_full_prefix_results():
    macd = deepcopy(INDICATOR_REGISTRY.resolve("macd", "1.0.0").definition.default_instance())
    cross = {
        "id": "cross", "kind": "formula",
        "implementation": {"name": "feature_formula", "version": "2.0.0"},
        "inputs": {"line": {"type": "series", "ref": "feature.macd"},
                   "signal": {"type": "series", "ref": "feature.macdSignal"}},
        "parameters": {"language": "feature_formula.v2",
                       "expression": "input.line > input.signal and input.line[-1] <= input.signal[-1]"},
        "condition": {"type": "always"}, "outputs": {"value": "crossed"},
    }
    cfg = {"version": "indicator_pack.v3", "computations": [macd, cross]}
    plan = ComputationCompiler().compile(cfg)
    assert supports_computation_replay(plan)
    data = rows()
    executor = ComputationExecutor()
    variables = {"symbol": "TEST", "timeframe": "1m"}
    expected = executor.execute(plan, data, variables=variables, node_config=cfg).feature_rows
    state, actual = {}, []
    for left, right in ((0, 1), (1, 30), (30, 155), (155, 156), (156, 220), (220, len(data))):
        output = executor.execute(plan, data[left:right], variables=variables, node_config=cfg, replay_state=state)
        actual.extend(output.feature_rows[-(right-left):])
    assert tuple(actual) == expected
    assert any(row["crossed"] is True for row in actual)
    assert len(state["previous_rows"]) == 1


def test_derived_recursive_series_window_keeps_native_warmup():
    cfg=config();cfg['derivedFeatures']={'value':'rolling_mean(ema50, 5)'}
    plan=ComputationCompiler().compile(cfg)
    executor=ComputationExecutor();data=rows();variables={'symbol':'TEST','timeframe':'1m','__replayIntervalSeconds__':60}
    expected=executor.execute(plan,data,variables=variables,node_config=cfg).feature_rows
    actual=[];state={}
    for a,b in [(0,1),(1,50),(50,53),(53,120),(120,len(data))]:
        result=executor.execute(plan,data[a:b],variables=variables,node_config=cfg,replay_state=state)
        actual.extend(result.feature_rows[-(b-a):])
    assert tuple(actual)==expected


def test_replay_uses_node_source_not_workflow_decision_identity():
    cfg=config();plan=ComputationCompiler().compile(cfg);executor=ComputationExecutor();data=rows(20)
    state={};decision={'symbol':'DECISION','timeframe':'5m','__replayIntervalSeconds__':300}
    a=executor.execute(plan,data[:15],variables=decision,node_config=cfg,replay_state=state)
    assert state['owner'][:2]==('TEST','1m') and state['owner'][3]==60
    b=executor.execute(plan,data[15:],variables={**decision,'symbol':'OTHER_DECISION','timeframe':'1d'},node_config=cfg,replay_state=state)
    full=executor.execute(plan,data,variables={'symbol':'TEST','timeframe':'1m'},node_config=cfg)
    assert list(a.feature_rows)+list(b.feature_rows[-5:])==list(full.feature_rows)
    assert state['count']==20
