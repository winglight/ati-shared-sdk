from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.exit_protection import MainProtectionPlan
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec


def payload():
    return {
        "strategyEESpec": {
            "runtime": {"timeframe": "5m"},
            "layers": {
                "risk": [{"ruleId": "initial", "type": "hardStop", "layer": "risk",
                          "params": {"mode": "fixed_points", "value": 1}}],
                "profit": [{"ruleId": "main", "type": "mainProtection", "layer": "profit", "params": {
                    "stages": [
                        {"stageId": "follow", "activation": {"threshold": 1},
                         "reference": {"mode": "atr", "distance": 2}},
                        {"stageId": "accelerate", "activation": {"threshold": 3, "impulse": {}},
                         "reference": {"mode": "bar_retrace", "fraction": .5, "impulse": {}}},
                    ],
                }}],
            },
        },
    }


def context(side="long"):
    return EEContext(position=EEPosition(symbol="SPY", side=side, quantity=100, entryPrice=100))


def bar(index, opening, close, *, side="long", atr=.5, **extra):
    sign = 1 if side == "long" else -1
    start, end = 100 + sign * opening, 100 + sign * close
    return EEMarketSnapshot(
        price=end, open=start, high=max(start, end) + .1, low=min(start, end) - .1,
        isBarClose=True, barIndex=index, timeframe="5m", atr=atr, **extra,
    )


@pytest.mark.parametrize("side", ["long", "short"])
def test_successor_replaces_tracker_retains_stop_and_survives_restore(side):
    spec = ExitEngineSpec.model_validate(payload())
    ctx = context(side)
    sign = 1 if side == "long" else -1
    evaluate_ee(spec, ctx, bar(0, 0, 0, side=side))
    follow = evaluate_ee(spec, ctx, bar(1, 0, 1.5, side=side))
    assert follow.explanation["protectionStageId"] == "follow"
    assert ctx.risk.initial_risk_points == 1
    takeover = evaluate_ee(spec, ctx, bar(2, 1.5, 3.5, side=side))
    assert takeover.explanation["protectionStageId"] == "accelerate"
    # The same completed bar's low is below the newly computed threshold.
    # It cannot retrospectively stop a position before the new stop existed.
    assert takeover.action.type == "MOVE_STOP"
    assert takeover.action.target_price == pytest.approx(100 + sign * 2.5)
    restored = EEContext.model_validate(ctx.model_dump(by_alias=True))
    # ATR now becomes extremely tight, but has lost control to impulse bars.
    unchanged = evaluate_ee(spec, restored, bar(3, 3.5, 3.6, side=side, atr=.01))
    # This tiny bar does not close near the favorable edge, so no impulse update.
    assert unchanged.action.type == "NO_ACTION"
    assert restored.risk.current_stop_price == takeover.action.target_price
    exit_decision = evaluate_ee(spec, restored, EEMarketSnapshot(price=100 + sign * 2.4))
    assert exit_decision.action.type == "EXIT_POSITION"
    assert exit_decision.action.reason == "current_stop_crossed"


def test_missing_successor_data_does_not_disable_current_tracker():
    spec = ExitEngineSpec.model_validate(payload())
    ctx = context()
    evaluate_ee(spec, ctx, bar(0, 0, 0))
    evaluate_ee(spec, ctx, bar(1, 0, 1.5))
    update = evaluate_ee(spec, ctx, EEMarketSnapshot(price=104, high=104, low=103.8, atr=.5, isBarClose=True, timeframe="5m"))
    assert update.explanation["protectionStageId"] == "follow"
    assert update.action.target_price == 103


def test_volume_filter_does_not_silently_ignore_missing_volume():
    raw = payload()
    raw["strategyEESpec"]["layers"]["profit"][0]["params"]["stages"][1]["activation"]["impulse"] = {
        "minVolumeMultiple": 1.5
    }
    spec = ExitEngineSpec.model_validate(raw)
    ctx = context()
    evaluate_ee(spec, ctx, bar(0, 0, 0))
    evaluate_ee(spec, ctx, bar(1, 0, 3.5))
    assert ctx.protection_states["main"].stage_id == "follow"


def test_duplicate_completed_bar_does_not_duplicate_reference_history():
    spec = ExitEngineSpec.model_validate(payload())
    ctx = context()
    market = bar(0, 0, 0)
    evaluate_ee(spec, ctx, market)
    evaluate_ee(spec, ctx, market)
    assert len(ctx.protection_states["main"].bars) == 1


def test_unrelated_timeframe_cannot_advance_protection():
    spec = ExitEngineSpec.model_validate(payload())
    ctx = context()
    evaluate_ee(spec, ctx, bar(0, 0, 0))
    evaluate_ee(spec, ctx, bar(1, 0, 1.5).model_copy(update={"timeframe": "1m"}))
    assert ctx.protection_states["main"].stage_id is None


def test_price_updates_advance_distance_stage_while_bar_stage_waits():
    raw = payload()
    stages = raw["strategyEESpec"]["layers"]["profit"][0]["params"]["stages"]
    stages[0]["updateOn"] = "on_price_update"
    stages[1]["updateOn"] = "on_bar_close"
    spec = ExitEngineSpec.model_validate(raw)
    ctx = context()
    evaluate_ee(spec, ctx, EEMarketSnapshot(price=100, atr=.5))
    first = evaluate_ee(spec, ctx, EEMarketSnapshot(price=101.5, atr=.5))
    assert first.explanation["protectionStageId"] == "follow"
    assert first.explanation["protectionUpdateOn"] == "on_price_update"
    assert first.action.target_price == pytest.approx(100.5)
    tick = evaluate_ee(spec, ctx, EEMarketSnapshot(price=103.5, atr=.5))
    assert tick.explanation["protectionStageId"] == "follow"
    assert tick.action.target_price == pytest.approx(102.5)
    assert ctx.protection_states["main"].stage_id == "follow"
    takeover = evaluate_ee(spec, ctx, bar(1, 3.5, 4.5))
    assert takeover.explanation["protectionStageId"] == "accelerate"
    assert takeover.explanation["protectionUpdateOn"] == "on_bar_close"
    held = evaluate_ee(spec, ctx, EEMarketSnapshot(price=104.7, atr=.01))
    assert held.action.type == "NO_ACTION"
    assert ctx.protection_states["main"].stage_id == "accelerate"


def test_legacy_plan_update_timing_is_copied_to_each_stage():
    plan = deepcopy(payload()["strategyEESpec"]["layers"]["profit"][0]["params"])
    plan["updateOn"] = "on_bar_close"
    parsed = MainProtectionPlan.model_validate(plan)
    assert [stage.update_on for stage in parsed.stages] == ["on_bar_close", "on_bar_close"]
    assert "updateOn" not in parsed.model_dump(by_alias=True)


def test_structure_waits_for_right_hand_confirmation():
    raw = payload()
    raw["strategyEESpec"]["layers"]["profit"][0]["params"]["stages"] = [{
        "stageId": "structure", "activation": {"threshold": 0},
        "reference": {"mode": "structure", "confirmationBars": 1},
    }]
    spec = ExitEngineSpec.model_validate(raw)
    ctx = context()
    evaluate_ee(spec, ctx, bar(0, 0, .5))
    evaluate_ee(spec, ctx, bar(1, .5, .2))
    assert ctx.protection_states["main"].stage_id is None
    # An explicit confirmed swing low, with one completed bar on each side.
    evaluate_ee(spec, ctx, EEMarketSnapshot(price=101, open=100.5, high=101.1, low=100.3,
                                         atr=.5, barIndex=2, isBarClose=True, timeframe="5m"))
    # First bar has a lower low; there is still no confirmed pivot at index 1.
    assert ctx.protection_states["main"].stage_id is None
    evaluate_ee(spec, ctx, EEMarketSnapshot(price=101.2, open=101, high=101.3, low=100.2,
                                         atr=.5, barIndex=3, isBarClose=True, timeframe="5m"))
    evaluate_ee(spec, ctx, EEMarketSnapshot(price=101.5, open=101.2, high=101.6, low=100.5,
                                         atr=.5, barIndex=4, isBarClose=True, timeframe="5m"))
    assert ctx.protection_states["main"].stage_id == "structure"
    assert ctx.risk.current_stop_price == pytest.approx(100.2)


@pytest.mark.parametrize("mode,value,atr", [("fixed_points", 1, None), ("percent", .01, None), ("atr_multiple", 2, .5)])
def test_initial_protection_sources_keep_same_r(mode, value, atr):
    raw = payload()
    raw["strategyEESpec"]["layers"]["risk"][0]["params"] = {"mode": mode, "value": value}
    spec = ExitEngineSpec.model_validate(raw)
    ctx = context()
    evaluate_ee(spec, ctx, EEMarketSnapshot(price=100, atr=atr))
    assert ctx.risk.initial_risk_points == 1
    assert ctx.risk.initial_stop_price == 99


@pytest.mark.parametrize("tracker_type", ["trailingStop", "trailing_stop", "TrailingStop"])
def test_conflicting_tracker_is_rejected_at_parse_boundary(tracker_type):
    raw = payload()
    raw["strategyEESpec"]["layers"]["profit"].append({
        "ruleId": "parallel", "type": tracker_type, "layer": "profit",
        "params": {"atrMultiple": 1, "riskRatio": 2, "activateAtRR": 1},
    })
    with pytest.raises(ValidationError, match="single active tracker"):
        ExitEngineSpec.model_validate(raw)


@pytest.mark.parametrize("mutate", [
    lambda p: p["stages"][1].update(stageId="follow"),
    lambda p: p["stages"][1]["activation"].update(threshold=.5),
    lambda p: p.update(updateOn="on_price_update"),
    lambda p: p["stages"][1].update(updateOn="on_price_update"),
    lambda p: p["stages"][1]["reference"].update(fraction=1.5),
    lambda p: p["stages"][0]["reference"].update(distance=float("nan")),
    lambda p: p["stages"][0]["reference"].update(unknown=True),
])
def test_invalid_plan_fails_instead_of_compiling_ignored_fields(mutate):
    plan = deepcopy(payload()["strategyEESpec"]["layers"]["profit"][0]["params"])
    mutate(plan)
    with pytest.raises(ValidationError):
        MainProtectionPlan.model_validate(plan)
