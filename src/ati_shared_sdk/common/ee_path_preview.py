"""Deterministic synthetic event paths evaluated by the production EE engine.

Full exits stop evaluation. A partial exit assumes an immediate fill solely to
illustrate how the remaining position would be managed; this is not a fill model.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee, initialize_ee_entry_protection
from .schemas.strategy_spec import ExitEngineSpec


class EEPathScenario(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", allow_inf_nan=False)
    scenario: Literal["trend_pullback", "gradual_trend", "range", "entry_failure"] = "trend_pullback"
    side: Literal["long", "short"] = "long"
    entry_price: float = Field(default=100, gt=0, alias="entryPrice")
    atr: float = Field(default=1, gt=0)
    quantity: float = Field(default=100, gt=0)


_PATHS = {
    "trend_pullback": [0, .2, .6, 1.2, 2, 2.6, 3.5, 5.5, 6.5, 6.2, 5.3, 4.1, 3],
    "gradual_trend": [0, .2, .6, 1.2, 1.5, 1.75, 2, 2.6, 3.5, 5.5, 6.5, 6.2, 5.3, 4.1, 3],
    "range": [0, .3, -.2, .6, .1, -.4, .4, .7, .2, -.3, .1, .4, 0],
    "entry_failure": [0, .1, -.2, -.6, -1.2, -2, -3, -3.2, -2.8, -3.5, -4],
}


def preview_ee_path(spec: ExitEngineSpec, scenario: EEPathScenario) -> dict[str, Any]:
    if spec.strategy_ee_spec is None:
        raise ValueError("An executable strategy EE plan is required")
    timeframe = spec.strategy_ee_spec.runtime.timeframe
    from .ee_engine import ee_runtime_interval_seconds
    interval = ee_runtime_interval_seconds(spec)
    if not interval:
        raise ValueError("A supported runtime timeframe is required")
    sign = 1 if scenario.side == "long" else -1
    prices = [scenario.entry_price + sign * step * scenario.atr for step in _PATHS[scenario.scenario]]
    if min(prices) <= 0:
        raise ValueError("The synthetic path reaches a nonpositive price; reduce ATR or increase entry price")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    context = EEContext(position=EEPosition(symbol="SYNTHETIC", side=scenario.side,
                        quantity=scenario.quantity, entryPrice=scenario.entry_price))
    initialize_ee_entry_protection(spec, context, atr=scenario.atr, timeframe=timeframe,
                                   timestamp=start.isoformat())
    signal_only = (
        not any(rule.enabled for rule in (*spec.strategy_ee_spec.layers.risk, *spec.strategy_ee_spec.layers.profit))
        and any(rule.enabled and rule.type == "reverseSignal" for rule in spec.strategy_ee_spec.layers.state)
    )
    if not context.risk.initial_risk_points and not signal_only:
        raise ValueError("The plan cannot establish initial protection from the supplied scenario")
    points = []
    stopped = False
    signal_index = len(prices) - 3 if scenario.scenario in {"trend_pullback", "gradual_trend"} else None
    for index, price in enumerate(prices):
        before_stop = context.risk.current_stop_price
        before_target = context.risk.current_take_profit_price
        previous = prices[max(0, index - 1)]
        timestamp = (start + timedelta(seconds=index * interval)).isoformat()
        decision = None
        if not stopped:
            context.state_metrics.holding_bars = index
            context.state_metrics.holding_seconds = index * interval
            # Each observation is a completed synthetic bar, with a range made
            # solely from its preceding and current observations. No future high
            # or low is available to the evaluator.
            decision = evaluate_ee(spec, context, EEMarketSnapshot(
                price=price, open=previous, high=max(previous, price), low=min(previous, price),
                atr=scenario.atr, timestamp=timestamp, barIndex=index, timeframe=timeframe,
                isBarClose=True, confirmedTimeframes=[timeframe], volume=200, averageVolume=100,
                signalSide=("short" if scenario.side == "long" else "long") if index == signal_index else None,
            ))
        was_stopped = stopped
        assumed_partial_fill = False
        if decision is not None:
            if decision.action.type == "EXIT_POSITION":
                stopped = True
            elif decision.action.type == "PARTIAL_EXIT":
                close_fraction = float(decision.action.close_percent or 0)
                if close_fraction > 1:
                    close_fraction /= 100
                if 0 < close_fraction < 1:
                    context.position.quantity *= 1 - close_fraction
                    assumed_partial_fill = True
        active_stages = {key: state.stage_id for key, state in context.protection_states.items()}
        points.append({
            "index": index, "elapsedSeconds": index * interval, "price": price,
            "stopBefore": None if was_stopped else before_stop,
            "stopAfter": None if stopped else context.risk.current_stop_price,
            "takeProfit": None if was_stopped else before_target,
            "protectionSource": None if was_stopped else context.risk.current_stop_rule_id,
            "activeStages": active_stages if not was_stopped else {},
            "state": "AWAITING_FILL" if stopped else context.state,
            "quantity": context.position.quantity,
            "action": decision.action.model_dump(mode="json", by_alias=True) if decision else None,
            "actionSource": decision.source.model_dump(mode="json", by_alias=True) if decision else None,
            "signalEvent": index == signal_index,
            "assumedPartialFill": assumed_partial_fill,
            "explanation": decision.explanation if decision else {},
        })
    return {"kind": "synthetic_ee_event_preview", "isBacktest": False,
            "scenario": scenario.model_dump(mode="json", by_alias=True),
            "initialRiskPoints": context.risk.initial_risk_points,
            "assumptions": ["Synthetic observations; constant ATR; volume is twice its synthetic average.",
                            "A confirmed opposite signal is emitted during the pullback in trend scenarios.",
                            "Stops update after testing the previous protection at each observation.",
                            "Partial exits assume immediate fills only to show the remaining plan; real fills are not simulated.",
                            "A full close action is a request, not a fill. Evaluation pauses there; subsequent prices are context only."],
            "points": points}
