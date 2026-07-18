"""Shared basic signal rule engine semantics."""

from __future__ import annotations

from typing import Any


def evaluate_basic_signal_rule(
    *,
    strategy_type: str,
    close: float | None,
    hma: float | None,
    rsi: float | None,
    adx: float | None = None,
    atr: float | None = None,
    direction: str = "long_short",
) -> dict[str, Any]:
    signal_type = str(strategy_type or "").strip().lower()
    normalized_direction = str(direction or "long_short").strip().lower()
    action = "HOLD"
    confidence = 0.4
    reason = "signal_rule_engine"
    trace: dict[str, Any] = {
        "rule": signal_type or "generic_signal_rule_engine",
        "checks": [],
        "reasons": [],
        "inputs": {
            "close": close,
            "hma": hma,
            "rsi": rsi,
            "adx": adx,
            "atr": atr,
            "direction": normalized_direction,
        },
    }

    if signal_type == "mnq_5m_buy_the_dip_mean_reversion":
        atr_threshold = (atr or 0.0) * 0.15
        trigger = (
            close is not None
            and hma is not None
            and rsi is not None
            and rsi <= 35.0
            and close <= (hma - atr_threshold)
        )
        trace["checks"] = [
            {"name": "close_present", "passed": close is not None, "value": close},
            {"name": "hma_present", "passed": hma is not None, "value": hma},
            {"name": "rsi_present", "passed": rsi is not None, "value": rsi},
            {"name": "rsi_oversold", "passed": rsi is not None and rsi <= 35.0, "value": rsi, "threshold": 35.0},
            {
                "name": "close_below_hma_minus_atr_buffer",
                "passed": close is not None and hma is not None and close <= (hma - atr_threshold),
                "value": close,
                "threshold": hma - atr_threshold if hma is not None else None,
                "atrThreshold": atr_threshold,
            },
        ]
        if trigger:
            action = "BUY"
            confidence = 0.72
            reason = "buy_the_dip_mean_reversion_setup"
        else:
            trace["reasons"] = [str(item["name"]) for item in trace["checks"] if not bool(item.get("passed"))]
    elif signal_type == "stock_swing_trend_breakout_research":
        trigger = (
            close is not None
            and hma is not None
            and rsi is not None
            and close > hma
            and rsi >= 55.0
            and (adx is None or adx >= 18.0)
        )
        trace["checks"] = [
            {"name": "close_present", "passed": close is not None, "value": close},
            {"name": "hma_present", "passed": hma is not None, "value": hma},
            {"name": "rsi_present", "passed": rsi is not None, "value": rsi},
            {"name": "close_above_hma", "passed": close is not None and hma is not None and close > hma, "value": close, "threshold": hma},
            {"name": "rsi_breakout", "passed": rsi is not None and rsi >= 55.0, "value": rsi, "threshold": 55.0},
            {"name": "adx_strength", "passed": adx is None or adx >= 18.0, "value": adx, "threshold": 18.0},
        ]
        if trigger:
            action = "BUY"
            confidence = 0.69
            reason = "stock_swing_breakout_setup"
        else:
            trace["reasons"] = [str(item["name"]) for item in trace["checks"] if not bool(item.get("passed"))]
    else:
        trace["checks"] = [
            {"name": "close_present", "passed": close is not None, "value": close},
            {"name": "hma_present", "passed": hma is not None, "value": hma},
            {"name": "rsi_present", "passed": rsi is not None, "value": rsi},
            {
                "name": "long_condition",
                "passed": close is not None and hma is not None and rsi is not None and close >= hma and rsi >= 50.0,
                "close": close,
                "hma": hma,
                "rsi": rsi,
            },
            {
                "name": "short_condition",
                "passed": close is not None and hma is not None and rsi is not None and close < hma and rsi < 50.0,
                "close": close,
                "hma": hma,
                "rsi": rsi,
            },
        ]
        if close is not None and hma is not None and rsi is not None:
            if close >= hma and rsi >= 50.0:
                action = "BUY"
                confidence = 0.72
            elif close < hma and rsi < 50.0:
                action = "SELL"
                confidence = 0.68
        if action == "HOLD":
            trace["reasons"] = [str(item["name"]) for item in trace["checks"] if not bool(item.get("passed"))]

    if normalized_direction == "long_only" and action == "SELL":
        action = "HOLD"
        reason = "direction_filter_blocked_short"
        confidence = 0.25
        trace.setdefault("reasons", []).append("direction_filter_blocked_short")
        trace["directionFilter"] = {"direction": normalized_direction, "blockedAction": "SELL"}
    elif normalized_direction == "short_only" and action == "BUY":
        action = "HOLD"
        reason = "direction_filter_blocked_long"
        confidence = 0.25
        trace.setdefault("reasons", []).append("direction_filter_blocked_long")
        trace["directionFilter"] = {"direction": normalized_direction, "blockedAction": "BUY"}

    return {
        "action": action,
        "confidence": confidence,
        "reason": reason,
        "trace": trace,
    }
