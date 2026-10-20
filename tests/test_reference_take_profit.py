import pytest
from ati_shared_sdk.common.ee_engine import (
    EEContext,
    EEPosition,
    EERiskState,
    EEMarketSnapshot,
    evaluate_ee,
    initialize_ee_entry_protection,
    reference_take_profit_price_from_signal,
)
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def spec(params=None):
    return compile_strategy_v3_exit(
        {
            "schemaVersion": "strategy-exit-lifecycle.v3",
            "rules": [
                {
                    "ruleId": "sl",
                    "layer": "risk",
                    "semantic": "hard_stop.fixed_points",
                    "triggerParams": {"mode": "fixed_points", "value": 5},
                },
                {
                    "ruleId": "midpoint",
                    "layer": "profit",
                    "semantic": "take_profit.reference_price",
                    "triggerParams": params
                    if params is not None
                    else {"mode": "reference_price", "reference": "midpoint"},
                },
            ],
        },
        timeframe="5m",
    )


def ctx(side, ref):
    return EEContext(
        position=EEPosition(symbol="MES", side=side, quantity=4, entryPrice=100),
        risk=EERiskState(initialTakeProfitPrice=ref),
    )


@pytest.mark.parametrize("side,ref,target", [("long", 102.125, 102), ("short", 97.875, 98)])
def test_frozen_target_and_restore(side, ref, target):
    s = spec()
    signal = {"referenceLevels": {"midpoint": ref}}
    c = ctx(side, reference_take_profit_price_from_signal(signal, s))
    t = initialize_ee_entry_protection(s, c)
    assert t["takeProfit"] == target and t["takeProfitRuleId"] == "midpoint"
    assert "entryDecision" not in t
    signal["referenceLevels"]["midpoint"] = 1000
    c = EEContext.model_validate(c.model_dump(by_alias=True))
    d = evaluate_ee(s, c, EEMarketSnapshot(price=target))
    assert d.action.type == "EXIT_POSITION" and d.action.target_price == target
    assert c.risk.initial_take_profit_price == ref


@pytest.mark.parametrize("value", [None, True, False, "bad", "NaN", float("inf"), float("-inf")])
def test_invalid_reference_no_fallback(value):
    s = spec()
    assert (
        reference_take_profit_price_from_signal({"referenceLevels": {"midpoint": value}}, s) is None
    )
    t = initialize_ee_entry_protection(s, ctx("long", None))
    assert t["takeProfit"] is None
    assert t["entryDecision"].action.type == "EXIT_POSITION"
    assert t["entryDecision"].action.target_price == 100
    assert t["entryDecision"].action.reason == "required_reference_take_profit_missing"


@pytest.mark.parametrize(
    "side,ref", [("long", 99), ("long", 100.125), ("short", 101), ("short", 99.875)]
)
def test_crossed_fill_risk_exit(side, ref):
    t = initialize_ee_entry_protection(spec(), ctx(side, ref))
    assert t["entryDecision"].action.type == "EXIT_POSITION"
    assert t["entryDecision"].action.reason == "invalid_reference_take_profit"
    assert t["entryDecision"].action.target_price == 100


@pytest.mark.parametrize(
    "params",
    [
        {"mode": "reference_price"},
        {"mode": "reference_price", "reference": ""},
        {"mode": "reference_price", "reference": False},
        {"mode": "reference_price", "reference": "midpoint", "rr": 2},
        {"mode": "reference_price", "reference": "midpoint", "value": 2},
    ],
)
def test_strict_contract(params):
    with pytest.raises(ValueError):
        spec(params)


def test_no_initial_risk_dependency():
    s = spec()
    s.strategy_ee_spec.layers.risk = []
    c = ctx("long", 102)
    assert initialize_ee_entry_protection(s, c)["takeProfit"] == 102
    assert evaluate_ee(s, c, EEMarketSnapshot(price=102)).action.type == "EXIT_POSITION"


def test_old_initialization_shape_unchanged():
    s = spec()
    s.strategy_ee_spec.layers.profit = []
    assert set(initialize_ee_entry_protection(s, ctx("long", None))) == {
        "stopLoss",
        "takeProfit",
        "initialRiskPoints",
        "stopRuleId",
        "takeProfitRuleId",
    }


def test_reference_schema_matches_runtime_and_required_fields():
    from jsonschema import validate, ValidationError
    from ati_shared_sdk.common.risk_ee_spec import build_strategy_exit_lifecycle_v3_json_schema

    schema = build_strategy_exit_lifecycle_v3_json_schema()
    raw = {
        "schemaVersion": "strategy-exit-lifecycle.v3",
        "rules": [
            {
                "ruleId": "mid",
                "enabled": True,
                "layer": "profit",
                "semantic": "take_profit.reference_price",
                "triggerParams": {
                    "mode": "reference_price",
                    "reference": "midpoint",
                    "orderType": "limit",
                },
            }
        ],
    }
    validate(raw, schema)
    compile_strategy_v3_exit(raw, timeframe="5m")
    for params in [
        {"mode": "reference_price"},
        {"mode": "reference_price", "reference": "   "},
        {"mode": "reference_price", "reference": "mid", "orderType": "market"},
        {"mode": "rr", "reference": "mid"},
    ]:
        raw["rules"][0]["triggerParams"] = params
        with pytest.raises(ValidationError):
            validate(raw, schema)
        with pytest.raises(ValueError):
            compile_strategy_v3_exit(raw, timeframe="5m")


def test_reference_target_cannot_be_overwritten_by_distance_initialization():
    from ati_shared_sdk.common.schemas.strategy_spec import EERuleSpec

    s = spec()
    s.strategy_ee_spec.layers.profit.append(
        EERuleSpec(ruleId="rr", layer="profit", type="takeProfit", params={"mode": "rr", "rr": 4})
    )
    c = ctx("long", 102.125)
    assert initialize_ee_entry_protection(s, c)["takeProfit"] == 102
    c.risk.current_take_profit_price = 120
    assert evaluate_ee(s, c, EEMarketSnapshot(price=102)).action.target_price == 102


def test_persisted_reference_is_finite_numeric_and_frozen():
    for bad in [True, False, "102", float("nan"), float("inf")]:
        with pytest.raises(ValueError):
            EERiskState(initialTakeProfitPrice=bad)
    risk = EERiskState(initialTakeProfitPrice=102)
    with pytest.raises(ValueError):
        risk.initial_take_profit_price = 103


def test_multiple_reference_targets_cannot_silently_share_first_binding():
    from ati_shared_sdk.common.schemas.strategy_spec import EERuleSpec
    from ati_shared_sdk.common.risk_ee_spec import require_executable_exit_engine_spec

    s = spec()
    s.strategy_ee_spec.layers.profit.append(
        EERuleSpec(
            ruleId="other",
            layer="profit",
            type="takeProfit",
            params={"mode": "reference_price", "reference": "other"},
        )
    )
    with pytest.raises(ValueError, match="Only one"):
        require_executable_exit_engine_spec(s)
    with pytest.raises(ValueError, match="Only one"):
        evaluate_ee(s, ctx("long", 102), EEMarketSnapshot(price=100))
