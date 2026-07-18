"""Shared volatility/range gate semantics."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Mapping, Sequence

from .indicators import atr_series


def evaluate_volatility_range_gate(
    bars: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    signal_timestamp: Any = None,
) -> dict[str, Any]:
    atr_len = max(_coerce_int(config.get("atrLen"), default=14), 1)
    range_lookback = max(_coerce_int(config.get("rangeLookback"), default=12), 2)
    min_atr_points = _coerce_float(config.get("minAtrPoints"))
    min_range_points = _coerce_float(config.get("minRangePoints"))
    min_range_atr = _coerce_float(config.get("minRangeAtr"))
    min_body_atr_ratio = _coerce_float(config.get("minBodyAtrRatio"))
    min_directional_efficiency = _coerce_float(config.get("minDirectionalEfficiency"))

    diagnostics: dict[str, Any] = {
        "atrLen": atr_len,
        "rangeLookback": range_lookback,
        "thresholds": {
            "minAtrPoints": min_atr_points,
            "minRangePoints": min_range_points,
            "minRangeAtr": min_range_atr,
            "minBodyAtrRatio": min_body_atr_ratio,
            "minDirectionalEfficiency": min_directional_efficiency,
        },
    }
    reasons: list[str] = []
    index = _resolve_signal_bar_index(bars, signal_timestamp)
    if index < 0 or index + 1 < max(atr_len, range_lookback):
        reasons.append("insufficient_bars")
    else:
        highs = [_coerce_float(bar.get("high")) for bar in bars]
        lows = [_coerce_float(bar.get("low")) for bar in bars]
        opens = [_coerce_float(bar.get("open")) for bar in bars]
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]
        atr_values = atr_series(highs, lows, closes, atr_len, timestamps=timestamps)
        atr = atr_values[index] if index < len(atr_values) else None
        start = max(0, index - range_lookback + 1)
        window_highs = [value for value in highs[start : index + 1] if value is not None]
        window_lows = [value for value in lows[start : index + 1] if value is not None]
        window_opens = opens[start : index + 1]
        window_closes = closes[start : index + 1]
        valid_bodies = [
            abs(float(close) - float(open_))
            for open_, close in zip(window_opens, window_closes, strict=False)
            if open_ is not None and close is not None
        ]
        range_points = (max(window_highs) - min(window_lows)) if window_highs and window_lows else None
        avg_body = (sum(valid_bodies) / len(valid_bodies)) if valid_bodies else None
        first_close = next((value for value in window_closes if value is not None), None)
        last_close = next((value for value in reversed(window_closes) if value is not None), None)
        body_atr_ratio = (avg_body / float(atr)) if avg_body is not None and atr not in (None, 0) else None
        range_atr = (range_points / float(atr)) if range_points is not None and atr not in (None, 0) else None
        directional_efficiency = (
            abs(float(last_close) - float(first_close)) / float(range_points)
            if first_close is not None and last_close is not None and range_points not in (None, 0)
            else None
        )
        diagnostics.update(
            {
                "barIndex": index,
                "atr": atr,
                "rangePoints": range_points,
                "rangeAtr": range_atr,
                "avgBody": avg_body,
                "bodyAtrRatio": body_atr_ratio,
                "directionalEfficiency": directional_efficiency,
            }
        )
        if atr is None:
            reasons.append("atr_unavailable")
        if min_atr_points is not None and (atr is None or atr < min_atr_points):
            reasons.append("atr_below_min")
        if min_range_points is not None and (range_points is None or range_points < min_range_points):
            reasons.append("range_below_min")
        if min_range_atr is not None and (range_atr is None or range_atr < min_range_atr):
            reasons.append("range_atr_below_min")
        if min_body_atr_ratio is not None and (body_atr_ratio is None or body_atr_ratio < min_body_atr_ratio):
            reasons.append("body_atr_ratio_below_min")
        if (
            min_directional_efficiency is not None
            and (directional_efficiency is None or directional_efficiency < min_directional_efficiency)
        ):
            reasons.append("directional_efficiency_below_min")

    return {
        "decision": "block" if reasons else "allow",
        "reason": "low_volatility_compression" if reasons else "volatility_range_gate_passed",
        "reasons": reasons,
        "diagnostics": diagnostics,
    }


def _resolve_signal_bar_index(bars: Sequence[Mapping[str, Any]], signal_timestamp: Any) -> int:
    index = len(bars) - 1
    signal_time = _parse_timestamp(signal_timestamp)
    if signal_time is None:
        return index
    matched_index: int | None = None
    for cursor, bar in enumerate(bars):
        bar_time = _parse_timestamp(bar.get("time") or bar.get("timestamp") or bar.get("end"))
        if bar_time is not None and bar_time <= signal_time:
            matched_index = cursor
    return matched_index if matched_index is not None else index


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _coerce_int(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None
