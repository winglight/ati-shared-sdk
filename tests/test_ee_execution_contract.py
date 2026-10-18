"""Enabled EE rules cannot silently disappear at compile/runtime boundaries."""
from copy import deepcopy

import pytest

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.risk_ee_spec import require_executable_exit_engine_spec
from ati_shared_sdk.common.spec_layering import StrategyExitLifecycleV3
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def lifecycle():
    return {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": [
        {"ruleId": "stop", "layer": "risk", "semantic": "hard_stop.fixed_points",
         "triggerParams": {"mode": "fixed_points", "unit": "points", "value": 4}},
        {"ruleId": "ladder", "layer": "profit", "semantic": "partial_take_profit.rr_ladder",
         "triggerParams": {"levels": [{"atRR": 1, "closePercent": .5},
                                      {"atRR": 2, "closePercent": 1}]}},
    ]}


def context(side="long"):
    return EEContext(position=EEPosition(symbol="MES", side=side, quantity=2, entryPrice=100))


@pytest.mark.parametrize("params", [
    {"value": 4},
    {"mode": "fixed_points", "unit": "atr", "value": 4},
    {"mode": "percent", "value": 4},
    *[{"mode": "fixed_points", "value": value} for value in [0, -1, True, "NaN", "Infinity"]],
])
def test_schema_and_compiler_reject_invalid_stop_with_valid_sibling(params):
    raw = lifecycle()
    raw["rules"][0]["triggerParams"] = params
    for boundary in [lambda value: StrategyExitLifecycleV3.model_validate(value, context={"strict_exit_contract": True}),
                     lambda value: compile_strategy_v3_exit(value, timeframe="5m")]:
        with pytest.raises(ValueError, match="(stop|decimal)"):
            boundary(raw)


@pytest.mark.parametrize("percent", [50, 100, 0, -1, True, "NaN", "Infinity"])
def test_partial_fraction_is_never_rescaled(percent):
    raw = lifecycle()
    raw["rules"][1]["triggerParams"]["levels"][0]["closePercent"] = percent
    with pytest.raises(ValueError, match="closePercent"):
        compile_strategy_v3_exit(raw, timeframe="5m")


def test_duplicate_ladder_threshold_cannot_silently_drop_second_level():
    raw = lifecycle()
    raw["rules"][1]["triggerParams"]["levels"][1]["atRR"] = "1.0"
    with pytest.raises(ValueError, match="duplicate atRR"):
        compile_strategy_v3_exit(raw, timeframe="5m")


@pytest.mark.parametrize("side", ["long", "short"])
def test_canonical_four_point_stop_and_half_then_remaining_ladder_execute(side):
    raw = lifecycle()
    original = deepcopy(raw)
    spec = compile_strategy_v3_exit(raw, timeframe="5m")
    ctx = context(side)
    sign = 1 if side == "long" else -1
    market = lambda price: EEMarketSnapshot(price=price, isBarClose=True, timeframe="5m")
    initial = evaluate_ee(spec, ctx, market(100))
    assert initial.action.type == "PLACE_STOP"
    assert initial.action.target_price == 100 - sign * 4
    first = evaluate_ee(spec, ctx, market(100 + sign * 4))
    assert first.action.type == "PARTIAL_EXIT"
    assert first.action.close_percent == .5
    second = evaluate_ee(spec, ctx, market(100 + sign * 8))
    assert second.action.type == "PARTIAL_EXIT"
    assert second.action.close_percent == 1
    assert evaluate_ee(spec, ctx, market(100 + sign * 8)).action.type == "NO_ACTION"
    stopped = evaluate_ee(spec, ctx, market(100 - sign * 4))
    assert stopped.action.type == "EXIT_POSITION"
    assert raw == original


@pytest.mark.parametrize("rule_index,params", [
    (0, {"value": 4}),
    (1, {"levels": [{"atRR": 1, "closePercent": 50}]}),
])
def test_runtime_and_activation_validate_each_rule_before_mutating_context(rule_index, params):
    spec = compile_strategy_v3_exit(lifecycle(), timeframe="5m")
    rules = [spec.strategy_ee_spec.layers.risk[0], spec.strategy_ee_spec.layers.profit[0]]
    rules[rule_index].params = params
    with pytest.raises(ValueError, match="EE rule"):
        require_executable_exit_engine_spec(spec)
    ctx = context()
    before = ctx.model_dump()
    with pytest.raises(ValueError, match="EE rule"):
        evaluate_ee(spec, ctx, EEMarketSnapshot(price=100, atr=2))
    assert ctx.model_dump() == before


def test_disabled_invalid_rule_is_preserved_without_blocking_other_enabled_rules():
    raw = lifecycle()
    raw["rules"][0].update(enabled=False, triggerParams={"value": 4})
    spec = compile_strategy_v3_exit(raw, timeframe="5m")
    assert spec.strategy_ee_spec.layers.risk[0].params == {"value": 4}
    assert evaluate_ee(spec, context(), EEMarketSnapshot(price=100)).action.type == "NO_ACTION"


@pytest.mark.parametrize('side,opposing', [('long', 'short'), ('short', 'long')])
def test_reverse_signal_reduce_only_emits_the_same_canonical_half_fraction(side, opposing):
    spec = compile_strategy_v3_exit({
        'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [{
            'ruleId': 'reverse', 'layer': 'state', 'semantic': 'reverse_signal.reduce_then_close',
            'triggerParams': {'policy': 'reduce_only', 'ownershipScope': 'any_route'},
        }],
    }, timeframe='5m')
    decision = evaluate_ee(spec, context(side), EEMarketSnapshot(
        price=100, isBarClose=True, timeframe='5m', signalSide=opposing))
    assert decision.action.type == 'PARTIAL_EXIT'
    assert decision.action.close_percent == 0.5
