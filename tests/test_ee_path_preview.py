import pytest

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
