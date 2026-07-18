"""Shared combined RSI pivot reversal signal semantics."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from .indicators import rsi_series


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        token = value.strip()
        if not token:
            return None
        try:
            return float(token)
        except ValueError:
            return None
    return None


def _coerce_int(value: Any, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _timestamp_to_iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def evaluate_combined_rsi_pivot_reversal(
    bars: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    latest: Mapping[str, Any] | None = None,
    latest_index: int | None = None,
) -> dict[str, Any]:
    latest_payload = dict(latest or {})
    if len(bars) < 8:
        return {
            "action": "HOLD",
            "confidence": 0.25,
            "reason": "rsi_pivot_reversal_insufficient_bars",
            "latest": latest_payload,
            "trace": {
                "rule": "combined_rsi_pivot_reversal",
                "reasons": ["insufficient_bars"],
                "bars": len(bars),
                "requiredBars": 8,
            },
        }

    resolved_latest_index = len(bars) - 1 if latest_index is None else latest_index
    closes = [_coerce_float(bar.get("close")) for bar in bars]
    highs = [_coerce_float(bar.get("high")) for bar in bars]
    lows = [_coerce_float(bar.get("low")) for bar in bars]
    rsi_values = rsi_series(closes, max(_coerce_int(config.get("rsiLen"), default=14), 1))
    left_bars = 3
    right_bars = 3
    pivot_index = resolved_latest_index - right_bars
    if pivot_index < left_bars or pivot_index <= 0:
        return {
            "action": "HOLD",
            "confidence": 0.25,
            "reason": "rsi_pivot_reversal_waiting_for_confirmation",
            "latest": latest_payload,
            "trace": {
                "rule": "combined_rsi_pivot_reversal",
                "reasons": ["waiting_for_confirmation"],
                "bars": len(bars),
                "pivotIndex": pivot_index,
                "leftBars": left_bars,
                "rightBars": right_bars,
            },
        }

    pivot_high = highs[pivot_index]
    pivot_low = lows[pivot_index]
    pivot_rsi = rsi_values[pivot_index]
    latest_close = closes[resolved_latest_index]
    previous_close = closes[resolved_latest_index - 1] if resolved_latest_index > 0 else None
    if None in {pivot_high, pivot_low, pivot_rsi, latest_close}:
        return {
            "action": "HOLD",
            "confidence": 0.25,
            "reason": "rsi_pivot_reversal_missing_values",
            "latest": latest_payload,
            "trace": {
                "rule": "combined_rsi_pivot_reversal",
                "reasons": ["missing_values"],
                "pivotHigh": pivot_high,
                "pivotLow": pivot_low,
                "pivotRsi": pivot_rsi,
                "latestClose": latest_close,
            },
        }

    low_window = lows[pivot_index - left_bars : pivot_index + right_bars + 1]
    high_window = highs[pivot_index - left_bars : pivot_index + right_bars + 1]
    has_confirmed_pivot_low = all(value is not None and pivot_low <= value for value in low_window)
    has_confirmed_pivot_high = all(value is not None and pivot_high >= value for value in high_window)

    long_trigger = (
        has_confirmed_pivot_low
        and float(pivot_rsi) <= 30.0
        and float(latest_close) > float(pivot_high)
        and (previous_close is None or float(previous_close) <= float(pivot_high))
    )
    short_trigger = (
        has_confirmed_pivot_high
        and float(pivot_rsi) >= 70.0
        and float(latest_close) < float(pivot_low)
        and (previous_close is None or float(previous_close) >= float(pivot_low))
    )

    latest_bar = bars[resolved_latest_index]
    merged_latest = dict(latest_payload)
    merged_latest["close"] = latest_close
    merged_latest["timestamp"] = (
        _timestamp_to_iso(latest_bar.get("time"))
        or _timestamp_to_iso(latest_bar.get("timestamp"))
        or merged_latest.get("timestamp")
    )
    if long_trigger:
        return {
            "action": "BUY",
            "confidence": 0.82,
            "reason": "rsi_pivot_reversal_long_confirmed",
            "latest": merged_latest,
            "trace": {
                "rule": "combined_rsi_pivot_reversal",
                "reasons": [],
                "checks": [
                    {"name": "confirmed_pivot_low", "passed": has_confirmed_pivot_low},
                    {"name": "pivot_rsi_oversold", "passed": float(pivot_rsi) <= 30.0, "value": pivot_rsi, "threshold": 30.0},
                    {"name": "breakout_above_pivot_high", "passed": float(latest_close) > float(pivot_high), "value": latest_close, "threshold": pivot_high},
                    {"name": "previous_close_not_already_above_pivot_high", "passed": previous_close is None or float(previous_close) <= float(pivot_high), "value": previous_close, "threshold": pivot_high},
                ],
            },
        }
    if short_trigger:
        return {
            "action": "SELL",
            "confidence": 0.82,
            "reason": "rsi_pivot_reversal_short_confirmed",
            "latest": merged_latest,
            "trace": {
                "rule": "combined_rsi_pivot_reversal",
                "reasons": [],
                "checks": [
                    {"name": "confirmed_pivot_high", "passed": has_confirmed_pivot_high},
                    {"name": "pivot_rsi_overbought", "passed": float(pivot_rsi) >= 70.0, "value": pivot_rsi, "threshold": 70.0},
                    {"name": "breakdown_below_pivot_low", "passed": float(latest_close) < float(pivot_low), "value": latest_close, "threshold": pivot_low},
                    {"name": "previous_close_not_already_below_pivot_low", "passed": previous_close is None or float(previous_close) >= float(pivot_low), "value": previous_close, "threshold": pivot_low},
                ],
            },
        }
    long_checks = [
        {"name": "confirmed_pivot_low", "passed": has_confirmed_pivot_low},
        {"name": "pivot_rsi_oversold", "passed": float(pivot_rsi) <= 30.0, "value": pivot_rsi, "threshold": 30.0},
        {"name": "breakout_above_pivot_high", "passed": float(latest_close) > float(pivot_high), "value": latest_close, "threshold": pivot_high},
        {"name": "previous_close_not_already_above_pivot_high", "passed": previous_close is None or float(previous_close) <= float(pivot_high), "value": previous_close, "threshold": pivot_high},
    ]
    short_checks = [
        {"name": "confirmed_pivot_high", "passed": has_confirmed_pivot_high},
        {"name": "pivot_rsi_overbought", "passed": float(pivot_rsi) >= 70.0, "value": pivot_rsi, "threshold": 70.0},
        {"name": "breakdown_below_pivot_low", "passed": float(latest_close) < float(pivot_low), "value": latest_close, "threshold": pivot_low},
        {"name": "previous_close_not_already_below_pivot_low", "passed": previous_close is None or float(previous_close) >= float(pivot_low), "value": previous_close, "threshold": pivot_low},
    ]
    return {
        "action": "HOLD",
        "confidence": 0.3,
        "reason": "rsi_pivot_reversal_no_confirmed_breakout",
        "latest": merged_latest,
        "trace": {
            "rule": "combined_rsi_pivot_reversal",
            "reasons": ["long:" + str(item["name"]) for item in long_checks if not bool(item.get("passed"))]
            + ["short:" + str(item["name"]) for item in short_checks if not bool(item.get("passed"))],
            "pivot": {
                "index": pivot_index,
                "high": pivot_high,
                "low": pivot_low,
                "rsi": pivot_rsi,
                "confirmedLow": has_confirmed_pivot_low,
                "confirmedHigh": has_confirmed_pivot_high,
            },
            "latest": {
                "close": latest_close,
                "previousClose": previous_close,
            },
            "checks": {
                "long": long_checks,
                "short": short_checks,
            },
        },
    }


def emit_combined_rsi_pivot_reversal_signals(
    bars: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    symbol: str | None = None,
    direction: str = "long_short",
    replay_source: str = "common_combined_rsi_pivot_reversal",
) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    normalized_direction = str(direction or "long_short").strip().lower()
    for latest_index, bar in enumerate(bars):
        decision = evaluate_combined_rsi_pivot_reversal(
            bars,
            config,
            latest_index=latest_index,
        )
        action = str(decision.get("action") or "").upper()
        if action not in {"BUY", "SELL"}:
            continue
        if normalized_direction == "long_only" and action == "SELL":
            continue
        if normalized_direction == "short_only" and action == "BUY":
            continue
        latest = decision.get("latest") if isinstance(decision.get("latest"), Mapping) else {}
        timestamp = _timestamp_to_iso(bar.get("timestamp")) or _timestamp_to_iso(bar.get("time"))
        close = _coerce_float(latest.get("close") if isinstance(latest, Mapping) else None)
        if close is None:
            close = _coerce_float(bar.get("close"))
        signals.append(
            {
                "symbol": symbol,
                "action": action,
                "side": action,
                "timestamp": timestamp,
                "entryPrice": close,
                "price": close,
                "reason": decision.get("reason"),
                "confidence": decision.get("confidence"),
                "barIndex": latest_index,
                "replaySource": replay_source,
                "trace": decision.get("trace"),
            }
        )
    return signals
