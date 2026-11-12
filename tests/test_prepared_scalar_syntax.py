"""Exact scalar syntax parity, including coercion and observable error order."""
import ast
from decimal import Decimal

import pytest
from ati_shared_sdk.common.strategy_semantics import window_dsl as wd


def outcome(call):
    try:
        value=call()
        return type(value),value
    except Exception as error:
        return type(error),error.args


@pytest.mark.parametrize('expression', [
    'not value', '-value', '+value', 'abs(value)', 'round(value)', 'round(value, digits)',
    'min(value, other)', 'max(value, other)', 'min(value)', 'max(value)',
    '[value, other]', '(value, other)', '{key: value, "other": other}',
    'container[key]', 'container[key] if flag else value',
    'min(None, 1 / 0)', 'max("bad", None)', 'round(value, 1 / 0)',
    'False and abs(1 / 0)', 'True or max(1 / 0, 0)',
    '1 if True else abs(1 / 0)', '0 > 1 > abs(1 / 0)',
    '[abs(value), -other, not flag]', '{key: 1 / 0}', 'container[1 / 0]',
])
@pytest.mark.parametrize('value,other', [(None,2), ('2.50','3'), (Decimal('2.50'),1),
                                        (True,False), ('bad',3), ([],[1]), (-2.5,3.5)])
def test_scalar_interpreter_exact_result_type_and_error(expression,value,other):
    tree=ast.parse(expression,mode='eval').body
    prepared=wd._prepare_scalar_expression(tree)
    extra={'value':value,'other':other,'digits':1,'key':'x',
           'container':{'x':value},'flag':False}
    assert outcome(lambda: prepared([{}],0,extra)) == outcome(lambda: wd._eval(tree,[{}],0,extra))


@pytest.mark.parametrize('container,key', [({'x':4},'x'), ({},'x'), (None,'x'),
    ([7,8],0), ([7,8],2), ([7,8],-1), ([7,8],'x'), ((7,8),1), ('abc',2)])
def test_dynamic_subscript_is_not_a_history_offset(container,key):
    tree=ast.parse('container[key]',mode='eval').body
    extra={'container':container,'key':key}
    assert outcome(lambda: wd._prepare_scalar_expression(tree)([{}],0,extra)) == outcome(
        lambda: wd._eval(tree,[{}],0,extra))


@pytest.mark.parametrize('expression', ['[left, right]', '(left, right)', '{left: right}',
                                      'min(left, right)', 'left[right]'])
def test_argument_and_container_evaluation_order(expression):
    class Observed(dict):
        def get(self,key,default=None):
            events.append(key)
            if key=='left' and expression=='left[right]': return {'k':3}
            return 'k' if key=='right' else 2
    tree=ast.parse(expression,mode='eval').body
    events=[]; canonical=outcome(lambda: wd._eval(tree,[{}],0,Observed()))
    expected=events[:];events.clear()
    prepared=outcome(lambda: wd._prepare_scalar_expression(tree)([{}],0,Observed()))
    assert prepared==canonical
    assert events==expected==['left','right']


def test_mutable_literal_containers_are_recreated_on_each_evaluation():
    for expression in ['[value]', '{"x": value}']:
        tree=ast.parse(expression,mode='eval').body
        prepared=wd._prepare_scalar_expression(tree)
        first=prepared([{}],0,{'value':1}); second=prepared([{}],0,{'value':2})
        assert first is not second
        assert first==wd._eval(tree,[{}],0,{'value':1})
        assert second==wd._eval(tree,[{}],0,{'value':2})


def test_custom_scalar_call_dispatch_disables_private_preparation(monkeypatch):
    from ati_shared_sdk.common.strategy_semantics import state_machine as sm
    from ati_shared_sdk.common.strategy_semantics.prepared_state_machine import (
        _prepare_state_machine, _scan_prepared_state_machine,
    )
    program=sm.compile_state_machine_config({'version':'feature_state_machine.v1',
        'windows':{},'machines':[],'exports':{'answer':'abs(close)'}})
    prepared=_prepare_state_machine(program); original=wd._eval_call; calls=[]
    def custom(*args,**kwargs):
        calls.append(1)
        return original(*args,**kwargs)
    monkeypatch.setattr(wd,'_eval_call',custom)
    assert not prepared.compatible()
    row=dict(symbol='SPY',timeframe='5m',timestamp='2024-01-02T00:00:00Z',
             open=1,high=2,low=0,close=1,volume=1)
    assert _scan_prepared_state_machine([row],prepared)==sm.scan_state_machine([row],program)
    assert calls == [1,1]


def test_public_large_batch_keeps_custom_call_dispatch(monkeypatch):
    from ati_shared_sdk.common.strategy_semantics import window_dsl as dsl
    program = dsl.compile_window_program({'result': 'abs(close)'})
    monkeypatch.setattr(dsl, '_eval_call', lambda node, rows, index, extra: 123)
    assert all(row['result'] == 123 for row in dsl.evaluate_window_program(
        [{'close': -2}] * 32, program))


def test_public_large_batch_keeps_custom_unary_dispatch(monkeypatch):
    from ati_shared_sdk.common.strategy_semantics import window_dsl as dsl
    program = dsl.compile_window_program({'result': '-close'})
    original = dsl._eval
    def custom(node, rows, index, extra):
        import ast
        return 123 if isinstance(node, ast.UnaryOp) else original(node, rows, index, extra)
    monkeypatch.setattr(dsl, '_eval', custom)
    assert all(row['result'] == 123 for row in dsl.evaluate_window_program(
        [{'close': -2}] * 32, program))
