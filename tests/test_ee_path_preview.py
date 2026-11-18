import pytest

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.ee_path_preview import EEPathScenario, preview_ee_path
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def spec(*, target=None, distance=1, staged=True):
    rules = [{"ruleId": "initial", "layer": "risk", "semantic": "hard_stop.fixed_points",
              "triggerParams": {"mode": "fixed_points", "unit": "points", "value": distance}}]
    if staged:
        rules.append({"ruleId": "main", "layer": "profit", "semantic": "protection.staged", "triggerParams": {
            "stages": [{"stageId": "follow", "activation": {"threshold": 1}, "reference": {"mode": "atr", "distance": 2}},
                       {"stageId": "accelerate", "activation": {"threshold": 3}, "reference": {"mode": "bar_retrace", "fraction": .5}}]}})
    if target:
        rules.append({"ruleId": "target", "layer": "profit", "semantic": "take_profit.rr", "triggerParams": {"rr": target}})
    return compile_strategy_v3_exit({"schemaVersion": "strategy-exit-lifecycle.v3", "rules": rules}, timeframe="5m")


@pytest.mark.parametrize("side", ["long", "short"])
def test_v3_stage_compilation_and_preview_share_monotonic_protection(side):
    result = preview_ee_path(spec(), EEPathScenario(side=side))
    points = result["points"]
    assert result["isBacktest"] is False
    stages = [point["activeStages"].get("main") for point in points]
    assert "follow" in stages
    assert "accelerate" in stages
    stops = [point["stopAfter"] for point in points if point["stopAfter"] is not None]
    assert stops == sorted(stops, reverse=side == "short")
    exit_index = next(index for index, point in enumerate(points) if point["action"] and point["action"]["type"] == "EXIT_POSITION")
    assert points[exit_index]["state"] == "AWAITING_FILL"
    assert all(point["action"] is None and point["stopAfter"] is None for point in points[exit_index + 1:])
    assert all(point["quantity"] == 100 for point in points), "preview must not fabricate filled quantity"


def test_initial_distance_changes_exit_and_target_is_engine_seeded():
    tight = preview_ee_path(spec(distance=1, target=2, staged=False), EEPathScenario(scenario="entry_failure"))
    wide = preview_ee_path(spec(distance=3, target=2, staged=False), EEPathScenario(scenario="entry_failure"))
    assert tight["points"][0]["takeProfit"] == 102
    assert wide["points"][0]["takeProfit"] == 106
    exit_at = lambda result: next(point["index"] for point in result["points"] if point["action"] and point["action"]["type"] == "EXIT_POSITION")
    assert exit_at(tight) < exit_at(wide)


@pytest.mark.parametrize(("side", "sign"), [("long", 1), ("short", -1)])
def test_break_even_waits_for_favorable_price_then_exits_on_retracement(side, sign):
    compiled = compile_strategy_v3_exit({
        "schemaVersion": "strategy-exit-lifecycle.v3",
        "rules": [
            {"ruleId": "initial", "layer": "risk", "semantic": "hard_stop.fixed_points",
             "triggerParams": {"mode": "fixed_points", "unit": "points", "value": 2}},
            {"ruleId": "be", "layer": "profit", "semantic": "break_even.after_rr",
             "triggerParams": {"activateAtRR": .8, "offset": 4}},
        ],
    }, timeframe="5m")
    context = EEContext(position=EEPosition(symbol="MNQ", side=side, quantity=1, entryPrice=100))

    def evaluate(profit):
        return evaluate_ee(compiled, context, EEMarketSnapshot(price=100 + sign * profit, atr=1))

    assert evaluate(0).action.type == "PLACE_STOP"
    for profit in (2, 4, 3):
        assert evaluate(profit).action.type == "NO_ACTION"
        assert context.risk.current_stop_price == 100 - sign * 2
    armed = evaluate(4.25)
    assert (armed.action.type, armed.source.rule_id, armed.action.target_price) == ("MOVE_STOP", "be", 100 + sign * 4)
    assert evaluate(5).action.type == "NO_ACTION"
    exited = evaluate(4)
    assert (exited.action.type, exited.source.rule_id, exited.action.reason) == (
        "EXIT_POSITION", "be", "current_stop_crossed",
    )

    points = preview_ee_path(compiled, EEPathScenario(side=side))["points"]
    armed_point = next(point for point in points if (point["action"] or {}).get("type") == "MOVE_STOP")
    exit_point = next(point for point in points if (point["action"] or {}).get("type") == "EXIT_POSITION")
    assert armed_point["index"] < exit_point["index"]
    assert armed_point["stopAfter"] == exit_point["stopBefore"] == 100 + sign * 4
    assert exit_point["actionSource"]["ruleId"] == "be"


def test_partial_exit_preview_continues_for_assumed_remaining_position():
    compiled = spec(staged=False)
    raw = compiled.model_dump(by_alias=True)
    raw["strategyEESpec"]["layers"]["profit"].append({"ruleId": "partial", "type": "partialTakeProfit", "layer": "profit",
        "params": {"levels": [{"atRR": 1, "closePercent": .5}]}})
    from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
    result = preview_ee_path(ExitEngineSpec.model_validate(raw), EEPathScenario())
    close = next(point for point in result["points"] if point["action"] and point["action"]["type"] == "PARTIAL_EXIT")
    assert close["quantity"] == 50
    assert close["assumedPartialFill"] is True
    assert any(point["stopAfter"] is not None for point in result["points"][close["index"] + 1:])
    assert sum(point["action"] is not None and point["action"]["type"] == "PARTIAL_EXIT" for point in result["points"]) == 1
