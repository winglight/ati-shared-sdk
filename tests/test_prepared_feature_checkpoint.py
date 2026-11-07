"""Real v6 graph: same causal features, Risk/EE, fees after JSON restart."""
import copy
import json
from datetime import datetime, timedelta

import pytest

from ati_shared_sdk.common.workflow_runtime import feature_checkpoint_replay
from ati_shared_sdk.common.strategy_semantics.indicators import session_vwap_series
from test_prepared_state_machine import actual_fixture
from test_prepared_historical_replay import run


def test_runtime_frame_copy_matches_deepcopy_alias_cycles_and_custom_protocols():
    from decimal import Decimal
    from collections import UserDict
    value = {'cells': [1, '2', None, True, 1.25, Decimal('1.5')], 'nested': {'values': [3]}}
    value['alias'] = value['nested']
    value['cycle'] = value
    value['custom'] = UserDict({'same': value['nested']})
    actual = feature_checkpoint_replay._copy_runtime_containers(value)
    expected = copy.deepcopy(value)
    assert actual['cells'] == expected['cells']
    assert actual['cycle'] is actual
    assert actual['nested'] is actual['alias'] is actual['custom']['same']
    actual['nested']['values'].append(4)
    assert value['nested']['values'] == [3]
    assert expected['nested']['values'] == [3]


def following_day(args):
    next_args = copy.deepcopy(args)
    next_args['warmup_bars'] = copy.deepcopy(args['warmup_bars'] + args['bars'])
    next_args['bars'] = [
        {**row, 'timestamp': (datetime.fromisoformat(row['timestamp']) + timedelta(days=1)).isoformat()}
        for row in args['bars']
    ]
    next_args['selected_at'] = (datetime.fromisoformat(args['selected_at']) + timedelta(days=1)).isoformat()
    for field in ('sessionOpen', 'sessionClose'):
        next_args['session'][field] = (datetime.fromisoformat(args['session'][field]) + timedelta(days=1)).isoformat()
    return next_args


def economic_facts(result):
    return {name: result[name] for name in (
        'trades', 'initialCash', 'endingCash', 'netPnl', 'equityCurve',
        'accountRiskTransitions', 'processedBars', 'positionFlat', 'roundCount', 'closedLotCount',
    )}


def test_actual_graph_restart_reuses_prefix_and_equals_original_full_source_path(monkeypatch):
    args = actual_fixture()
    first = run(args)
    assert first['featureReplay']['status'] == 'rebuilt'
    assert first['roundCount'] > 0
    checkpoint = json.loads(json.dumps(first['featureCheckpoint'], allow_nan=False))
    second_args = following_day(args)
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import session_vwap
    kernel = session_vwap.session_vwap_series
    work = []
    def observed(rows, **kwargs):
        work.append(len(rows))
        return kernel(rows, **kwargs)
    monkeypatch.setattr(session_vwap, 'session_vwap_series', observed)
    restored = run(second_args, feature_checkpoint=checkpoint)
    assert work == [78]
    assert restored['featureReplay'] == {'status': 'restored', 'reusedSourceRows': 578}
    rebuilt = run(second_args)
    assert work[-1] == 656
    assert economic_facts(restored) == economic_facts(rebuilt)
    assert restored['featureCheckpoint'] == rebuilt['featureCheckpoint']
    # Independent original graph path, with no prefix shortcut.
    monkeypatch.setattr(feature_checkpoint_replay, 'supports_native_computation_replay', lambda graph: False)
    original = run(second_args)
    assert original['featureReplay']['status'] == 'unsupported'
    assert economic_facts(restored) == economic_facts(original)


@pytest.mark.parametrize('change', ['source', 'state', 'identity', 'score_overlap', 'engine'])
def test_changed_or_corrupt_prefix_rebuilds_from_the_same_origin(change):
    args = actual_fixture()
    first = run(args)
    checkpoint = json.loads(json.dumps(first['featureCheckpoint']))
    next_args = following_day(args)
    if change == 'source':
        next_args['warmup_bars'][100]['volume'] += 1
    elif change == 'state':
        checkpoint['state']['checksum'] = 'corrupt'
    elif change == 'identity':
        checkpoint['identity'] = 'wrong-workflow'
    elif change == 'score_overlap':
        checkpoint['sourceCount'] += 1
    else:
        next_args['execution']['commissionPerContract'] = 2
    actual = run(next_args, feature_checkpoint=checkpoint)
    expected = run(next_args)
    assert actual['featureReplay']['status'] == 'invalidated'
    assert actual['featureReplay']['reusedSourceRows'] == 0
    assert economic_facts(actual) == economic_facts(expected)


def test_prefix_feature_state_size_stays_bounded_across_sessions():
    args = actual_fixture()
    result = run(args)
    initial_size = len(json.dumps(result['featureCheckpoint']))
    for _ in range(5):
        args = following_day(args)
        result = run(args, feature_checkpoint=json.loads(json.dumps(result['featureCheckpoint'])))
        assert result['featureReplay']['status'] == 'restored'
    assert len(json.dumps(result['featureCheckpoint'])) < initial_size * 1.1


def test_vwap_json_checkpoint_crosses_reset_dst_zero_volume_and_missing_price():
    rows = [
        {'timestamp': stamp, 'close': price, 'volume': volume}
        for stamp, price, volume in [
            ('2026-03-06T14:29:00Z', 10, 1), ('2026-03-06T14:30:00Z', 20, 2),
            ('2026-03-06T14:31:00Z', None, 1), ('2026-03-06T14:32:00Z', 99, 0),
            ('2026-03-09T13:29:00Z', 30, 1), ('2026-03-09T13:30:00Z', 40, 2),
            ('2026-03-09T13:31:00Z', 50, 2),
        ]
    ]
    options = dict(price_source='close', session_timezone='America/New_York', reset_time='09:30:00')
    expected = session_vwap_series(rows, **options)
    state = {}
    actual = []
    for row in rows:
        actual += session_vwap_series([row], state=state, **options)
        state = json.loads(json.dumps(state))
    assert actual == expected == [10, 20, 20, 20, 30, 40, 45]
    assert len(state) == 4


def test_shared_checkpoint_codec_preserves_mapping_keys_and_aware_clocks():
    from decimal import Decimal
    from datetime import UTC
    value = {('A', 1): [datetime(2026, 1, 1, tzinfo=UTC), Decimal('1.2300'), (1, 2)],
             'payload': ['datetime', 'categorical-user-data']}
    frozen = feature_checkpoint_replay.encode_replay_state(value)
    assert feature_checkpoint_replay.decode_replay_state(json.loads(json.dumps(frozen))) == value
    frozen['payload'][0] = 'wrong'
    with pytest.raises(ValueError, match='checksum'):
        feature_checkpoint_replay.decode_replay_state(frozen)
