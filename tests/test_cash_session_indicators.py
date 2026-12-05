from datetime import UTC, datetime, timedelta
import json

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import decode_replay_state, encode_replay_state


def minutes(day, count=390, *, open_hour=14):
    start = datetime.fromisoformat(day).replace(hour=open_hour, minute=30, tzinfo=UTC)
    return [dict(timestamp=start + timedelta(minutes=index), timeframe='1m', is_closed=True,
                 open=100., high=105., low=100., close=101., volume=1.) for index in range(count)]


def compute(name, rows, state=None):
    kernel = INDICATOR_REGISTRY.resolve(name, '1.0.0')
    inputs = {port.name: [row[port.name] for row in rows] for port in kernel.definition.input_ports}
    params = {param.name: param.default for param in kernel.definition.parameters}
    return kernel.compute(KernelExecutionContext(rows, {}, {}, replay_state=state), inputs, params)


@pytest.mark.parametrize(('day', 'minutes_count', 'minimum'), [('2024-11-27', 390, 351), ('2024-11-29', 210, 189)])
def test_ibs_publishes_confirmed_calendar_close_with_90_percent_coverage(day, minutes_count, minimum):
    name = 'us_cash_session_ohlc'
    rows = minutes(day, minutes_count)
    sample = [rows[4], *rows[-(minimum - 1):]]
    result = compute(name, sample)
    assert result['ibs'] == [None] * (minimum - 1) + [.2]
    assert [result[field][-1] for field in ('open', 'high', 'low', 'close')] == [100., 105., 100., 101.]
    assert all(value is None for value in compute(name, sample[1:])['ibs'])
    assert all(value is None for value in compute(name, sample[:-1])['ibs'])
    assert all(value is None for value in compute(name, [rows[5], *sample[1:]])['ibs'])
    state = {}
    assert compute(name, sample[:120], state)['ibs'] + compute(name, sample[120:], state)['ibs'] == result['ibs']


def test_ibs_holiday_dst_and_flat_session():
    name = 'us_cash_session_ohlc'
    assert compute(name, minutes('2024-11-28'))['ibs'] == [None] * 390
    march = minutes('2024-03-11', open_hour=13)
    assert compute(name, march)['ibs'][-1] == .2
    for row in march:
        row.update(high=100., close=100.)
    assert compute(name, march)['ibs'][-1] is None
    with pytest.raises(ValueError, match='closed minute bars'):
        compute(name, [dict(march[0], is_closed=False)])


def test_prior_poc_uses_early_close_and_minute_vwap_without_future_data():
    name = 'us_cash_prior_session_poc'
    prior = minutes('2024-11-29', 210)
    current = minutes('2024-12-02')
    for row in prior:
        row.update(high=100.25, low=100., close=100.25)
    for row in current:
        row.update(open=105., high=105., low=105., close=105.)
    assert compute(name, prior)['poc'] == [None] * len(prior)
    expected = [None] * len(prior) + [100.25] * len(current)
    assert compute(name, [*prior, *current])['poc'] == expected
    state = {}
    assert compute(name, prior[:-1], state)['poc'] + compute(name, [prior[-1], *current], state)['poc'] == expected
    assert compute(name, [*prior[:16], *prior[17:], *current])['poc'][-1] is None
    assert compute(name, [*prior, *minutes('2024-12-03')])['poc'][-1] is None


def test_prior_poc_lower_tick_breaks_equal_vwap_distance():
    prior = minutes('2024-11-29', 210)
    for index, row in enumerate(prior):
        row.update(high=100.25, close=100.25 if index % 2 else 100.)
    result = compute('us_cash_prior_session_poc', [*prior, minutes('2024-12-02')[0]])
    assert result['poc'][-1] == 100.


@pytest.mark.parametrize(('stride', 'last_width', 'poc'), [(11, 4, 20511.50),
                                                           (11, 5, 20511.50),
                                                           (16, 4, 20744.00)])
def test_prior_poc_keeps_exact_ticks_on_wide_sessions(stride, last_width, poc):
    name = 'us_cash_prior_session_poc'
    prior = minutes('2024-11-27')
    for index, row in enumerate(prior):
        width = 11 if index < 372 else last_width if index == 372 else 0
        low = (80_000 + stride * index) * .25 if width else 20_000.
        row.update(open=low, low=low, close=low, high=low + max(width - 1, 0) * .25, volume=width)
    current = minutes('2024-11-29', 1)
    expected = [None] * len(prior) + [poc]
    assert compute(name, prior + current)['poc'] == expected
    state = {}
    left = compute(name, prior[:372], state)['poc']
    restored = decode_replay_state(json.loads(json.dumps(encode_replay_state(state), allow_nan=False)))
    assert left + compute(name, prior[372:] + current, restored)['poc'] == expected


def test_prior_poc_resumes_legacy_per_tick_checkpoint():
    prior = minutes('2024-11-29', 210)
    state = {'day': '2024-11-29', 'last_open': prior[0]['timestamp'], 'count': 1,
             'volume': 1., 'price_volume': 306., 'profile': {tick: 1 / 21 for tick in range(400, 421)}}
    result = compute('us_cash_prior_session_poc', prior[1:] + minutes('2024-12-02', 1), state)
    assert result['poc'] == [None] * 209 + [102.]


def test_prior_poc_bar_limit_reports_session_date_and_bin_count():
    row = minutes('2024-11-27', 1)[0]
    row.update(high=row['low'] + 4096 * .25)
    with pytest.raises(ValueError, match=r'2024-11-27 09:30 EST spans 4097 price bins \(limit 4096\)'):
        compute('us_cash_prior_session_poc', [row])


def test_registered_features_advance_through_serialized_workflow_pages():
    config = {'version': 'indicator_pack.v3', 'computations': [
        INDICATOR_REGISTRY.resolve(name, '1.0.0').definition.default_instance()
        for name in ('us_cash_session_ohlc', 'us_cash_prior_session_poc')]}
    plan = ComputationCompiler().compile(config)
    assert supports_computation_replay(plan)
    rows = [*minutes('2024-11-29', 210), *minutes('2024-12-02')]
    for row in rows:
        row['symbol'] = 'NQ'

    def execute(page, replay_state=None):
        return ComputationExecutor().execute(plan, page, variables={'symbol': 'NQ', 'timeframe': '1m'},
                                            node_config=config, replay_state=replay_state).feature_rows

    full = execute(rows)
    state = {}
    left = execute(rows[:150], state)
    resumed = decode_replay_state(json.loads(json.dumps(encode_replay_state(state), allow_nan=False)))
    right = execute(rows[150:], resumed)
    assert [*left, *right[-(len(rows) - 150):]] == list(full)
    assert full[209]['session_ibs'] == .2
    assert full[209]['prior_session_poc'] is None
    assert full[210]['prior_session_poc'] == 102.
