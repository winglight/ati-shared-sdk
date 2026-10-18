"""Batch and JSON-checkpoint scans must preserve DSL value types exactly."""
import copy
import json
from decimal import Decimal

import pytest

from ati_shared_sdk.common.strategy_semantics.state_machine import (
    StateMachineError, compile_state_machine_config, scan_state_machine,
)
from test_window_dependency_order import _config, _rows, _scan_chunks


@pytest.mark.parametrize('expression', [
    '(1, 2)', '[1, 2]', '{1: 2}', '{1: "integer", "1": "string"}',
    '{(1, 2): [3, (4, 5)]}',
    '{"kind": "tuple", "items": [1, 2]}',
    '{None: (True, False), 2.5: {"nested": [(1, 2)]}}',
])
def test_json_checkpoint_preserves_literal_types(expression):
    config = _config({'pair': expression, 'ok': f'pair[-1] == {expression}'})
    compiled = compile_state_machine_config(config)
    rows = _rows(8)
    original = copy.deepcopy(rows)
    batch = scan_state_machine(rows, compiled)
    chunked, trace, checkpoint = _scan_chunks(rows, compiled, (1, 2, 1, 1, 3))
    assert chunked == batch.feature_rows
    assert [row['ok'] for row in chunked] == [False] + [True] * 7
    assert trace == batch.transition_trace
    assert checkpoint == json.loads(json.dumps(batch.checkpoints))
    assert rows == original


def test_tuple_and_list_keep_distinct_runtime_semantics():
    compiled = compile_state_machine_config(_config(
        {'tuple_value': '(1,2)', 'list_value': '[1,2]',
         'different': 'tuple_value[-1] != list_value[-1]'}))
    outputs, _, _ = _scan_chunks(_rows(3), compiled, (1,1,1))
    assert [row['different'] for row in outputs] == [False, True, True]
    assert isinstance(outputs[-1]['tuple_value'], tuple)
    assert isinstance(outputs[-1]['list_value'], list)


@pytest.mark.parametrize('payload', [[], {'kind':'unknown','items':[]},
    {'kind':'tuple','items':1}, {'kind':'dict','items':[[1]]},
    {'kind':'dict','items':[[1,2],[1,3]]}, {'kind':'tuple','items':[], 'extra':True}])
def test_corrupt_history_value_requires_replay(payload):
    compiled = compile_state_machine_config(_config({'pair':'(1,2)','ok':'pair[-1] == (1,2)'}))
    first = scan_state_machine(_rows(2)[:1], compiled)
    checkpoint = json.loads(json.dumps(first.checkpoints))
    checkpoint['SYNTHETIC']['historyRows'][0]['pair'] = payload
    with pytest.raises(StateMachineError) as error:
        scan_state_machine(_rows(2)[1:], compiled, checkpoints=checkpoint)
    assert error.value.code == 'state_machine_replay_required'


def test_old_checkpoint_encoding_requires_fixed_origin_replay():
    compiled = compile_state_machine_config(_config({'a':'close[-1]'}))
    first = scan_state_machine(_rows(2)[:1], compiled)
    checkpoint = json.loads(json.dumps(first.checkpoints))
    checkpoint['SYNTHETIC'].pop('historyValueEncoding')
    with pytest.raises(StateMachineError) as error:
        scan_state_machine(_rows(2)[1:], compiled, checkpoints=checkpoint)
    assert error.value.code == 'state_machine_replay_required'
    assert scan_state_machine(_rows(2), compiled).feature_rows[-1]['a'] == 1


@pytest.mark.parametrize('expression', [
    '(1, 2)', '{1: 2}', '{(1, 2): [3, (4, 5)]}',
    '{"kind": "tuple", "items": [1, 2]}',
])
def test_json_checkpoint_preserves_machine_variable_value_types(expression):
    config = _config({'pair': expression}, {
        'saved': 'machine.test.variables.saved',
        'ok': f'machine.test.variables.saved == {expression}',
    })
    machine = config['machines'][0]
    machine['variables'] = {'saved': None}
    machine['transitions'] = [{
        'id': 'save', 'from': '*', 'to': 'TRACK', 'when': 'barIndex == 0',
        'set': {'saved': 'pair'},
    }]
    compiled = compile_state_machine_config(config)
    batch = scan_state_machine(_rows(8), compiled)
    chunked, traces, checkpoint = _scan_chunks(_rows(8), compiled, (1, 2, 1, 1, 3))
    assert [row['ok'] for row in chunked] == [True] * 8
    assert chunked == batch.feature_rows
    assert traces == batch.transition_trace
    assert checkpoint == json.loads(json.dumps(batch.checkpoints))


@pytest.mark.parametrize('expression', [
    '(1, 2)', '{1: 2}', '{(1, 2): [3, (4, 5)]}',
    '{"kind": "dict", "items": [[1, 2]]}',
])
def test_json_checkpoint_preserves_store_record_value_types(expression):
    config = _config(exports={
        'marked': 'machine.test.stores.samples[parameters.zero].matched == True',
    })
    config['parameters'] = {'zero': 0}
    machine = config['machines'][0]
    machine['stores'] = {'samples': {'type': 'level_set', 'maxItems': 8}}
    machine['transitions'] = [
        {'id': 'save', 'from': '*', 'to': 'TRACK', 'when': 'barIndex == 0',
         'storeOps': [{'store': 'samples', 'op': 'insert',
                       'value': "{'value': " + expression + "}"}]},
        {'id': 'mark', 'from': '*', 'to': 'TRACK', 'when': 'barIndex > 0',
         'storeOps': [{'store': 'samples', 'op': 'mark',
                       'when': f'item.value == {expression}', 'mark': 'matched'}]},
    ]
    compiled = compile_state_machine_config(config)
    batch = scan_state_machine(_rows(8), compiled)
    chunked, traces, checkpoint = _scan_chunks(_rows(8), compiled, (1, 2, 1, 1, 3))
    assert [row['marked'] for row in batch.feature_rows] == [False] + [True] * 7
    assert chunked == batch.feature_rows
    assert traces == batch.transition_trace
    assert checkpoint == json.loads(json.dumps(batch.checkpoints))


def test_json_checkpoint_preserves_native_decimal_ohlc_and_window_precision():
    prices = [
        Decimal('1.2300'), Decimal('-0.000'),
        Decimal('9007199254740993.0000000000000000001'), Decimal('1E-1000'),
        Decimal('2.5000'), Decimal('3.750'), Decimal('4.125'), Decimal('5.000'),
    ]
    rows = _rows(len(prices))
    for row, price in zip(rows, prices, strict=True):
        row.update({field: price for field in ('open', 'high', 'low', 'close', 'volume')})
    compiled = compile_state_machine_config(_config({'value': 'close', 'prior': 'value[-1]'}))
    batch = scan_state_machine(rows, compiled)
    chunked, traces, checkpoint = _scan_chunks(rows, compiled, (1, 2, 1, 1, 3))
    assert chunked == batch.feature_rows
    assert traces == batch.transition_trace
    assert checkpoint == json.loads(json.dumps(batch.checkpoints, allow_nan=False))
    assert chunked[0]['prior'] is None
    for index, row in enumerate(chunked):
        for field in ('open', 'high', 'low', 'close', 'volume', 'value'):
            assert isinstance(row[field], Decimal)
            assert row[field].as_tuple() == prices[index].as_tuple()
        if index:
            assert isinstance(row['prior'], Decimal)
            assert row['prior'].as_tuple() == prices[index - 1].as_tuple()


def test_json_checkpoint_preserves_nested_decimal_tuple_mapping_keys():
    rows = _rows(8)
    for index, row in enumerate(rows):
        row['close'] = Decimal(f'{index + 1}.123456789012345678901234500')
    config = _config({
        'payload': '{(close, 1): [close, {"price": (close,)}]}',
        'prior': 'payload[-1]',
        'ok': 'payload[-1] == {(close[-1], 1): [close[-1], {"price": (close[-1],)}]}',
    })
    compiled = compile_state_machine_config(config)
    batch = scan_state_machine(rows, compiled)
    chunked, traces, checkpoint = _scan_chunks(rows, compiled, (1, 2, 1, 1, 3))
    assert chunked == batch.feature_rows
    assert traces == batch.transition_trace
    assert checkpoint == json.loads(json.dumps(batch.checkpoints, allow_nan=False))
    assert [row['ok'] for row in chunked] == [False] + [True] * 7
    for index, row in enumerate(chunked[1:], start=1):
        key = next(iter(row['prior']))
        assert isinstance(key, tuple) and isinstance(key[0], Decimal)
        assert key[0].as_tuple() == rows[index - 1]['close'].as_tuple()


@pytest.mark.parametrize('items', [[], [1], [True], ['invalid'], [''], ['1', '2']])
def test_invalid_decimal_checkpoint_payload_requires_replay(items):
    compiled = compile_state_machine_config(_config({'prior': 'close[-1]'}))
    first = scan_state_machine(_rows(2)[:1], compiled)
    checkpoint = json.loads(json.dumps(first.checkpoints))
    checkpoint['SYNTHETIC']['historyRows'][0]['close'] = {'kind': 'decimal', 'items': items}
    with pytest.raises(StateMachineError) as error:
        scan_state_machine(_rows(2)[1:], compiled, checkpoints=checkpoint)
    assert error.value.code == 'state_machine_replay_required'


@pytest.mark.parametrize('corruption', [
    'missing_history_fields', 'missing_machines', 'wrong_partition',
    'wrong_history_timestamp', 'out_of_order_history', 'legacy_schema',
])
def test_incomplete_or_wrong_identity_checkpoint_requires_replay(corruption):
    config = _config({'prior': 'close[-2]'}, {'saved': 'machine.test.variables.saved'})
    machine = config['machines'][0]
    machine['variables'] = {'saved': 0}
    machine['transitions'] = [{
        'id': 'save', 'from': '*', 'to': 'TRACK', 'when': 'barIndex == 0',
        'set': {'saved': 'close'},
    }]
    compiled = compile_state_machine_config(config)
    rows = _rows(3)
    first = scan_state_machine(rows[:2], compiled)
    checkpoint = json.loads(json.dumps(first.checkpoints))
    saved = checkpoint['SYNTHETIC']
    assert saved['schemaVersion'] == 'state_checkpoint.v2'
    if corruption == 'missing_history_fields':
        saved['historyRows'][0] = {}
    elif corruption == 'missing_machines':
        saved['machines'] = {}
    elif corruption == 'wrong_partition':
        saved['historyRows'][0]['symbol'] = 'ANOTHER_SYMBOL'
    elif corruption == 'wrong_history_timestamp':
        saved['historyRows'][-1]['timestamp'] = '2026-01-01T00:01:30Z'
    elif corruption == 'out_of_order_history':
        saved['historyRows'].reverse()
    else:
        saved['schemaVersion'] = 'state_checkpoint.v1'
    with pytest.raises(StateMachineError) as error:
        scan_state_machine(rows[2:], compiled, checkpoints=checkpoint)
    assert error.value.code == 'state_machine_replay_required'
