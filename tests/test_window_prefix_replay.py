"""Exact prefix reducers: linear work and bounded, typed JSON checkpoints."""
import copy
import json
from dataclasses import replace
from decimal import Decimal

import pytest

from ati_shared_sdk.common.strategy_semantics import window_dsl
from ati_shared_sdk.common.strategy_semantics.state_machine import (
    StateMachineError, compile_state_machine_config, scan_state_machine,
)
from test_window_dependency_order import _config, _rows, _scan_chunks


def configuration():
    return _config({
        'flag': 'close % 7 == 0', 'count': 'cumulative_count(flag)',
        'since': 'bars_since(flag)', 'value': 'value_when(flag, close, 2)',
        'prior': 'count[-2]', 'smooth': 'rolling_sum(count, 3, 1)',
    }, {'signal': 'value != None and since == 0'})


def legacy(program):
    return replace(program, windows=replace(program.windows, prefix_outputs={}),
                   requires_unbounded_history=True)


def test_sparse_matches_batch_partitions_and_json_restart_equal_scan_oracle():
    compiled = compile_state_machine_config(configuration())
    assert not compiled.requires_unbounded_history
    rows = _rows(211)
    original = copy.deepcopy(rows)
    reference = scan_state_machine(rows, legacy(compiled))
    full = scan_state_machine(rows, compiled)
    assert full.feature_rows == reference.feature_rows
    assert full.transition_trace == reference.transition_trace
    for sizes in [(1,) * len(rows), (17, 1, 6, 32, 1), (70, 70, 71)]:
        output, traces, checkpoint = _scan_chunks(rows, compiled, sizes)
        assert output == reference.feature_rows
        assert traces == reference.transition_trace
        assert checkpoint == json.loads(json.dumps(full.checkpoints))
        assert len(checkpoint['SYNTHETIC']['historyRows']) == 2
    assert rows == original


@pytest.mark.parametrize('value', ['(close, None)', '{1: close, "1": (True, False)}', 'close[-1]'])
def test_matched_values_preserve_types_and_missing_values(value):
    rows = _rows(25)
    for row in rows:
        row['close'] = Decimal(str(row['close']))
    compiled = compile_state_machine_config(_config({'found': f'value_when(True, {value}, 2)'}))
    assert compiled.windows.prefix_outputs
    expected = scan_state_machine(rows, legacy(compiled))
    actual, _, _ = _scan_chunks(rows, compiled, (1,) * len(rows))
    assert actual == expected.feature_rows


@pytest.mark.parametrize('expression', [
    'value_when(close > 0, close, parameters.n)',
    '1 if close > 0 else cumulative_count(close > 0)',
    'rolling_sum(cumulative_count(close > 0), 3, 1)',
    'value_when(close > 0, cumulative_count(close > 0))',
    'value_when(True, answer, 1)',
])
def test_nonlocal_or_dynamic_searches_keep_exact_fallback(expression):
    config = _config({'answer': expression})
    config['parameters'] = {'n': 1}
    compiled = compile_state_machine_config(config)
    assert compiled.requires_unbounded_history
    assert not compiled.windows.prefix_outputs
    full = scan_state_machine(_rows(12), compiled)
    output, _, checkpoint = _scan_chunks(_rows(12), compiled, (1,) * 12)
    assert output == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_machine_scoped_searches_do_not_reuse_row_only_accumulators():
    config = _config({'count': 'cumulative_count(close > 0)'},
                     {'count': 'cumulative_count(close > machine.test.variables.threshold)'})
    config['machines'][0]['variables'] = {'threshold': 4}
    compiled = compile_state_machine_config(config)
    assert compiled.requires_unbounded_history
    full = scan_state_machine(_rows(), compiled)
    assert _scan_chunks(_rows(), compiled)[0] == full.feature_rows


@pytest.mark.parametrize('corruption', ['missing', 'count', 'last', 'values', 'shape'])
def test_invalid_prefix_accumulator_requires_replay(corruption):
    compiled = compile_state_machine_config(configuration())
    rows = _rows(25)
    checkpoint = copy.deepcopy(scan_state_machine(rows[:20], compiled).checkpoints)
    # Work with typed state through the same serialization boundary as clients.
    from ati_shared_sdk.common.strategy_semantics.state_machine import _decode_history_value, _encode_history_value
    saved = checkpoint['SYNTHETIC']
    state = _decode_history_value(saved['windowPrefixStates'])
    if corruption == 'missing':
        del state['count']
    elif corruption == 'count':
        state['count']['count'] = True
    elif corruption == 'last':
        state['since']['lastMatch'] = 50
    elif corruption == 'values':
        state['value']['values'] = []
    else:
        state['count'] = []
    saved['windowPrefixStates'] = _encode_history_value(state)
    with pytest.raises(StateMachineError) as error:
        scan_state_machine(rows[20:], compiled, checkpoints=json.loads(json.dumps(checkpoint)))
    assert error.value.code == 'state_machine_replay_required'


def test_work_and_total_checkpoint_bytes_scale_linearly(monkeypatch):
    calls = 0
    evaluate = window_dsl._eval
    def counted(node, rows, index, extra):
        nonlocal calls
        if isinstance(node, window_dsl.ast.Name) and node.id == 'flag':
            calls += 1
        return evaluate(node, rows, index, extra)
    monkeypatch.setattr(window_dsl, '_eval', counted)
    counts, sizes = [], []
    config = _config({'a': 'bars_since(flag)', 'b': 'cumulative_count(flag)',
                      'c': 'value_when(flag, close, 1)'})
    compiled = compile_state_machine_config(config)
    for count in (100, 200):
        calls = 0
        total = 0
        checkpoints = None
        for row in [{**row, 'flag': i % 11 == 0} for i, row in enumerate(_rows(count))]:
            result = scan_state_machine([row], compiled, checkpoints=checkpoints)
            checkpoints = json.loads(json.dumps(result.checkpoints))
            assert checkpoints['SYNTHETIC']['historyRows'] == []
            total += len(json.dumps(checkpoints))
        counts.append(calls)
        sizes.append(total)
    assert counts == [300, 600]
    assert sizes[1] < 2.1 * sizes[0]


def test_accumulators_are_isolated_by_symbol():
    program = compile_state_machine_config(configuration())
    rows = [item for row in _rows(35) for item in (row, {**row, 'symbol': 'OTHER', 'close': 7})]
    full = scan_state_machine(rows, program)
    first = scan_state_machine(rows[:20], program)
    rest = scan_state_machine(rows[20:], program, checkpoints=json.loads(json.dumps(first.checkpoints)))
    key = lambda row: (row['symbol'], row['timestamp'])
    assert {key(row): row for row in first.feature_rows + rest.feature_rows} == {key(row): row for row in full.feature_rows}
    assert rest.checkpoints == full.checkpoints


def test_unselected_match_error_is_deferred_until_historical_selection():
    program = compile_state_machine_config(_config({'value': 'value_when(True, round(payload), 1)'}))
    rows = [{**row, 'payload': 'invalid' if i == 0 else i} for i, row in enumerate(_rows(2))]
    reference = legacy(program)
    first = scan_state_machine(rows[:1], program)
    assert first.feature_rows == scan_state_machine(rows[:1], reference).feature_rows
    for compiled, checkpoint in ((program, json.loads(json.dumps(first.checkpoints))), (reference, None)):
        with pytest.raises(TypeError):
            scan_state_machine(rows[1:] if checkpoint else rows, compiled, checkpoints=checkpoint)
