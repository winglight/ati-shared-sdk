"""Private scalar plans preserve the public interpreter and checkpoint contract."""
import ast
import json
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.strategy_semantics import state_machine as sm, window_dsl as wd
from ati_shared_sdk.common.strategy_semantics.prepared_state_machine import (
    _prepare_state_machine, _scan_prepared_state_machine,
)
from ati_shared_sdk.common.execution_position_context import ExecutionPositionContextSnapshot


def config():
    return {'version': 'feature_state_machine.v1', 'windows': {
        'positive': 'close > 1', 'lagged': 'close[-1]',
        'seen': 'cumulative_count(close > 1)', 'last': 'value_when(close > 1, close)',
    }, 'machines': [{'id': 'm', 'initialState': 'IDLE',
        'variables': {'counter': 0}, 'transitions': [
            {'id': 'enter', 'from': '*', 'to': 'ACTIVE', 'when': 'positive',
             'set': {'counter': 'counter + 1'}}]}],
        'exports': {'value': 'machine.m.variables.counter', 'result': 'lagged if positive else last'}}


def rows(n=70):
    return [dict(symbol='SPY', timeframe='5m',
        timestamp=(datetime(2024, 1, 2, tzinfo=UTC) + timedelta(minutes=i*5)).isoformat(),
        open=1., high=3., low=0., close=float(i % 4), volume=1., is_closed=True) for i in range(n)]


def replay(call, data, size):
    cp=None; values=[]; trace=[]
    for start in range(0, len(data), size):
        result=call(data[start:start+size], checkpoints=cp)
        values.extend(result.feature_rows); trace.extend(result.transition_trace)
        cp=json.loads(json.dumps(result.checkpoints))
    return values, trace, cp


@pytest.mark.parametrize('size', [1, 7, 31, 32, 33, 70])
def test_rows_traces_and_serialized_checkpoints_equal_across_chunk_sizes(size):
    program=sm.compile_state_machine_config(config()); prepared=_prepare_state_machine(program)
    assert replay(lambda r, **kw: _scan_prepared_state_machine(r, prepared, **kw), rows(), size) == replay(
        lambda r, **kw: sm.scan_state_machine(r, program, **kw), rows(), size)


def test_multiple_partitions_and_restart():
    program=sm.compile_state_machine_config(config()); prepared=_prepare_state_machine(program)
    data=[row for source in rows(10) for row in (source, {**source, 'symbol':'QQQ'})]
    assert replay(lambda r, **kw: _scan_prepared_state_machine(r, prepared, **kw), data, 2) == replay(
        lambda r, **kw: sm.scan_state_machine(r, program, **kw), data, 2)
    first=_scan_prepared_state_machine(data[:8], prepared)
    restarted=_prepare_state_machine(sm.compile_state_machine_config(config()))
    assert _scan_prepared_state_machine(data[8:], restarted, checkpoints=json.loads(json.dumps(first.checkpoints))) == sm.scan_state_machine(data[8:], program, checkpoints=first.checkpoints)


@pytest.mark.parametrize('expression', [
    'False and (1 / 0 > 0)', 'True or (1 / 0 > 0)',
    '1 if True else 1 / 0', '0 > 1 > (1 / 0)',
    'close == null', 'close != null', 'close + "2"',
    'abs(close)', 'round(close, 1)', 'close[-1]',
])
@pytest.mark.parametrize("location", ["windows", "exports"])
def test_scalar_results_and_errors_preserve_evaluation_order(expression, location):
    cfg={'version':'feature_state_machine.v1','windows':{},'machines':[], 'exports':{'answer':expression}}
    if location == 'windows':
        cfg['windows']={'calculated':expression}; cfg['exports']={'answer':'calculated'}
    program=sm.compile_state_machine_config(cfg); prepared=_prepare_state_machine(program)
    def outcome(call):
        try: return ('ok', call())
        except Exception as error: return (type(error), error.args)
    assert outcome(lambda: _scan_prepared_state_machine(rows(1), prepared)) == outcome(lambda: sm.scan_state_machine(rows(1), program))


def test_public_ast_and_config_mutation_do_not_change_owned_plan():
    program=sm.compile_state_machine_config(config()); prepared=_prepare_state_machine(program)
    baseline=_scan_prepared_state_machine(rows(2), prepared)
    program.exports['value'].tree.body=ast.Constant(value=999)
    program.config['parameters']={'unused':42}
    assert _scan_prepared_state_machine(rows(2), prepared) == baseline
    assert sm.scan_state_machine(rows(2), program).feature_rows[-1]['value'] == 999


@pytest.mark.parametrize('module,name', [(sm,'evaluate_expression'), (wd,'evaluate_expression'),
                                         (wd,'_eval'), (wd,'_prepare_scalar_expression'),
                                         (sm,'_prepare_scalar_expression'),
                                         (sm,'evaluate_window_program'), (wd,'evaluate_window_program')])
def test_custom_evaluator_falls_back_before_and_after_preparation(monkeypatch,module,name):
    program=sm.compile_state_machine_config(config()); prepared=_prepare_state_machine(program)
    original=getattr(module,name); calls=[]
    def observed(*args, **kwargs):
        calls.append(1); return original(*args, **kwargs)
    monkeypatch.setattr(module,name,observed)
    assert not prepared.compatible()
    later=_prepare_state_machine(program)
    assert not later.compatible()
    assert _scan_prepared_state_machine(rows(2), prepared) == sm.scan_state_machine(rows(2), program)
    if name not in {'_prepare_scalar_expression','evaluate_window_program'}: assert calls


@pytest.mark.parametrize('position', ['flat','held','pending','bad_clock','bad_symbol','missing'])
def test_position_snapshot_validation_is_not_skipped(position):
    cfg={'version':'feature_state_machine.v1','executionPositionContext':'native_flat_pending.v1',
         'windows':{}, 'machines':[], 'exports':{'eligible':'executionIsFlat and not executionPendingEntry'}}
    program=sm.compile_state_machine_config(cfg); prepared=_prepare_state_machine(program)
    row=rows(1)[0]
    snap=ExecutionPositionContextSnapshot('workflow', 'QQQ' if position=='bad_symbol' else 'SPY','5m',
        rows(2)[1]['timestamp'] if position=='bad_clock' else row['timestamp'],
        1. if position=='held' else 0., 'long' if position=='held' else None,
        'pending' if position=='pending' else None, None)
    kw=dict(execution_position_context=None if position=='missing' else snap,
            execution_position_timezone='America/New_York', execution_position_runtime_mode='backtest')
    if position in {'bad_clock','bad_symbol','missing'}:
        with pytest.raises(ValueError, match='execution_position_'):
            _scan_prepared_state_machine([row], prepared, **kw)
    else:
        result=_scan_prepared_state_machine([row], prepared, **kw)
        assert result == sm.scan_state_machine([row], program, **kw)
        assert result.feature_rows[0]['eligible'] is (position=='flat')


def test_checkpoints_have_no_plans_and_preparation_is_independently_owned():
    program=sm.compile_state_machine_config(config()); prepared=_prepare_state_machine(program)
    # Preparation is private and scoped by the engine cache, not a global cache.
    assert _prepare_state_machine(program).program is not prepared.program
    result=replay(lambda r, **kw: _scan_prepared_state_machine(r, prepared, **kw), rows(), 1)
    json.dumps(result)
    assert set(result[2]['SPY']) == set(sm.scan_state_machine(rows(), program).checkpoints['SPY'])


def test_single_bar_uses_both_prepared_evaluator_sets_without_rebuilding():
    prepared=_prepare_state_machine(sm.compile_state_machine_config(config()))
    calls={'machine':0, 'window':0}
    for label, evaluators in [('machine',prepared.machine_evaluators), ('window',prepared.window_evaluators)]:
        for key, original in tuple(evaluators.items()):
            def observed(*args, _label=label, _original=original):
                calls[_label] += 1
                return _original(*args)
            evaluators[key]=observed
    first_maps=(id(prepared.machine_evaluators),id(prepared.window_evaluators))
    replay(lambda r, **kw: _scan_prepared_state_machine(r, prepared, **kw), rows(10), 1)
    assert calls['machine'] > 10 and calls['window'] >= 10
    assert first_maps == (id(prepared.machine_evaluators),id(prepared.window_evaluators))


def test_custom_scan_without_private_keyword_keeps_original_call_shape(monkeypatch):
    program=sm.compile_state_machine_config(config()); prepared=_prepare_state_machine(program)
    original=sm.scan_state_machine; calls=[]
    def custom(rows, program, *, checkpoints=None):
        calls.append(1)
        return original(rows, program, checkpoints=checkpoints)
    monkeypatch.setattr(sm, 'scan_state_machine', custom)
    assert not prepared.compatible()
    assert _scan_prepared_state_machine(rows(2), prepared) == original(rows(2), program)
    assert calls == [1]
    assert not _prepare_state_machine(program).compatible()
