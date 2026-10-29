import copy
import pytest
from ati_shared_sdk.common.pretrade_risk import bind_pretrade_risk_rule, resolve_pretrade_risk_distance
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule


def ee(semantic='atr_multiple', value=2, enabled=True):
    return {'enabled':enabled, 'strategyEESpec': {'layers': {'risk': [
        {'type':'hard_stop', 'enabled':True, 'params': {'mode':semantic,'value':value}}
    ]}}}


def test_binding_uses_same_configured_stop_and_does_not_mutate_inputs():
    rule = {'type':'max_risk_per_trade','params':{'maxRiskPerTrade':100}}
    original = copy.deepcopy(rule)
    bound = bind_pretrade_risk_rule(rule, scope='order', exit_engine_spec=ee())
    assert bound['params']['atrMultiple'] == 2
    for atr, expected in [(10,'allow'), (60,'block')]:
        decision = evaluate_runtime_risk_rule(bound, scope='order', signal={'symbol':'NVDA','atr':atr},
            default_quantity=1, point_value_resolver=lambda symbol:1)
        assert decision['decision'] == expected
        assert decision['metrics']['estimatedRisk'] == atr * 2
        assert resolve_pretrade_risk_distance({}, ee(), atr) == atr * 2
    assert rule == original


@pytest.mark.parametrize('spec,atr', [(None,10),(ee(enabled=False),10),(ee(),None),(ee(),float('nan'))])
def test_missing_stop_or_observation_fails_closed(spec, atr):
    rule = {'type':'max_risk_per_trade','params':{'maxRiskPerTrade':100}}
    bound = bind_pretrade_risk_rule(rule, scope='order', exit_engine_spec=spec)
    decision = evaluate_runtime_risk_rule(bound, scope='order', signal={'symbol':'NVDA','atr':atr},
        point_value_resolver=lambda symbol:1)
    assert decision['decision'] == 'block'
    assert resolve_pretrade_risk_distance({}, spec, atr) is None


def test_explicit_risk_override_and_declared_distance_keep_precedence():
    rule = {'type':'max_risk_per_trade','params':{'atrMultiple':3}}
    assert bind_pretrade_risk_rule(rule, scope='order', exit_engine_spec=ee()) is rule
    assert bind_pretrade_risk_rule(rule, scope='preEntry', exit_engine_spec=ee()) is rule
    assert resolve_pretrade_risk_distance({'riskDistance':7}, ee(), 10) == 7
    assert resolve_pretrade_risk_distance({}, ee('fixed_points',4), 10) == 4


def test_fixed_mnq_stop_binds_without_atr_and_enforces_quantity_and_budget():
    rule = {'type': 'max_risk_per_trade', 'params': {'maxRiskPerTrade': 86.78}}
    original = copy.deepcopy(rule)
    bound = bind_pretrade_risk_rule(rule, scope='order', exit_engine_spec=ee('fixed_points', 40))
    assert bound['params']['stopDistancePoints'] == 40
    for quantity, expected in [(1, 'allow'), (2, 'block')]:
        result = evaluate_runtime_risk_rule(bound, scope='order', signal={'symbol': 'MNQ', 'quantity': quantity},
            default_quantity=quantity, point_value_resolver=lambda symbol: 2)
        assert result['decision'] == expected
        assert result['metrics']['estimatedRisk'] == quantity * 80
    assert rule == original


def test_disabled_fixed_stop_does_not_invent_planned_risk():
    rule = {'type': 'max_risk_per_trade', 'params': {'maxRiskPerTrade': 86.78}}
    assert bind_pretrade_risk_rule(rule, scope='order', exit_engine_spec=ee('fixed_points', 40, enabled=False)) is rule


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), "invalid", -2, 0])
def test_invalid_explicit_risk_override_never_falls_back_to_ee(invalid):
    rule = {"type":"max_risk_per_trade", "params":{"maxRiskPerTrade":100,"atrMultiple":invalid}}
    bound = bind_pretrade_risk_rule(rule, scope="order", exit_engine_spec=ee())
    assert bound is rule
    decision = evaluate_runtime_risk_rule(bound, scope="order", signal={"symbol":"NVDA","atr":10},
        point_value_resolver=lambda symbol:1)
    assert decision["decision"] == "block"
