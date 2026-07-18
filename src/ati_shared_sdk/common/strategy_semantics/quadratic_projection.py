"""Quadratic projection signal semantics shared by Studio runners."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from .indicators import atr_series


@dataclass(frozen=True)
class QuadraticProjectionEvaluation:
    feature_rows: list[dict[str, Any]]
    signals: list[dict[str, Any]]


def _to_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None:
        return None
    return str(value)


def _sort_bars(bars: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        [dict(item) for item in bars if isinstance(item, Mapping)],
        key=lambda row: str(row.get("timestamp") or row.get("time") or row.get("end") or row.get("start") or ""),
    )


def _ema(values: Sequence[float | None], length: int) -> list[float | None]:
    length = max(length, 1)
    alpha = 2.0 / (length + 1.0)
    result: list[float | None] = []
    current: float | None = None
    for value in values:
        if value is None:
            result.append(current)
            continue
        current = value if current is None else (value * alpha) + (current * (1.0 - alpha))
        result.append(current)
    return result


def _feature_config(config: Mapping[str, Any], feature_type: str) -> Mapping[str, Any]:
    features = config.get("features")
    if not isinstance(features, Sequence) or isinstance(features, (str, bytes)):
        return {}
    for item in features:
        if isinstance(item, Mapping) and str(item.get("type") or "") == feature_type:
            params = item.get("params")
            return params if isinstance(params, Mapping) else item
    return {}


def _has_feature(config: Mapping[str, Any], feature_type: str) -> bool:
    return bool(_feature_config(config, feature_type))


def supports_quadratic_projection_semantics(indicator_config: Mapping[str, Any], signal_config: Mapping[str, Any]) -> bool:
    rule_engine_id = str(signal_config.get("ruleEngineId") or "").strip().lower()
    feature_set_id = str(indicator_config.get("featureSetId") or "").strip().lower()
    return (
        rule_engine_id == "quadratic_projection_bias_rules"
        or feature_set_id == "quadratic_projection_features"
        or (
            _has_feature(indicator_config, "quadratic_regression_projection")
            and _has_feature(indicator_config, "regression_confidence")
            and _has_feature(indicator_config, "ema")
            and _has_feature(indicator_config, "candle_volume_delta")
            and _has_feature(indicator_config, "atr_projection_bands")
        )
    )


def _solve_3x3(matrix: list[list[float]], vector: list[float]) -> tuple[float, float, float] | None:
    rows = [matrix[index][:] + [vector[index]] for index in range(3)]
    for col in range(3):
        pivot = max(range(col, 3), key=lambda row: abs(rows[row][col]))
        if abs(rows[pivot][col]) < 1e-12:
            return None
        rows[col], rows[pivot] = rows[pivot], rows[col]
        divisor = rows[col][col]
        rows[col] = [value / divisor for value in rows[col]]
        for row in range(3):
            if row == col:
                continue
            factor = rows[row][col]
            rows[row] = [value - factor * rows[col][idx] for idx, value in enumerate(rows[row])]
    return rows[0][3], rows[1][3], rows[2][3]


def weighted_quadratic_projection(
    values: Sequence[float | None],
    end_index: int,
    lookback: int,
    projection_length: int,
    weight_strength: float,
) -> tuple[float | None, float | None, float | None]:
    start = end_index - lookback + 1
    if start < 0:
        return None, None, None
    window = values[start : end_index + 1]
    if len(window) < lookback or any(value is None for value in window):
        return None, None, None
    n = len(window)
    sums = [[0.0 for _ in range(3)] for _ in range(3)]
    rhs = [0.0, 0.0, 0.0]
    weighted_values: list[tuple[float, float]] = []
    for offset, raw in enumerate(window):
        x = float(offset)
        y = float(raw)
        weight = 1.0 + (max(weight_strength, 0.0) * (offset / max(n - 1, 1)))
        powers = [x * x, x, 1.0]
        for row in range(3):
            rhs[row] += weight * powers[row] * y
            for col in range(3):
                sums[row][col] += weight * powers[row] * powers[col]
        weighted_values.append((y, weight))
    solved = _solve_3x3(sums, rhs)
    if solved is None:
        return None, None, None
    a, b, c = solved
    current_x = float(n - 1)
    projected_x = current_x + float(max(projection_length, 1))
    fitted_current = (a * current_x * current_x) + (b * current_x) + c
    projected_end = (a * projected_x * projected_x) + (b * projected_x) + c
    segment_slope = (projected_end - fitted_current) / max(float(projection_length), 1.0)
    weighted_mean = sum(y * weight for y, weight in weighted_values) / sum(weight for _, weight in weighted_values)
    ss_tot = sum(weight * ((y - weighted_mean) ** 2) for y, weight in weighted_values)
    ss_res = 0.0
    for offset, (y, weight) in enumerate(weighted_values):
        x = float(offset)
        fitted = (a * x * x) + (b * x) + c
        ss_res += weight * ((y - fitted) ** 2)
    r_squared = 1.0 if ss_tot <= 1e-12 else max(0.0, min(1.0, 1.0 - (ss_res / ss_tot)))
    return projected_end, segment_slope, r_squared


def evaluate_quadratic_projection_signals(
    bars: Sequence[Mapping[str, Any]],
    indicator_config: Mapping[str, Any],
    signal_config: Mapping[str, Any],
    *,
    symbol: str | None = None,
    replay_source: str = "quadratic_projection_shared",
) -> QuadraticProjectionEvaluation:
    rows = _sort_bars(bars)
    opens = [_to_float(row.get("open")) for row in rows]
    highs = [_to_float(row.get("high")) for row in rows]
    lows = [_to_float(row.get("low")) for row in rows]
    closes = [_to_float(row.get("close")) for row in rows]
    volumes = [_to_float(row.get("volume")) or 0.0 for row in rows]
    timestamps = [row.get("timestamp") or row.get("time") or row.get("end") or row.get("start") for row in rows]

    projection_cfg = _feature_config(indicator_config, "quadratic_regression_projection")
    confidence_cfg = _feature_config(indicator_config, "regression_confidence")
    ema_cfg = _feature_config(indicator_config, "ema")
    volume_cfg = _feature_config(indicator_config, "candle_volume_delta")
    atr_cfg = _feature_config(indicator_config, "atr_projection_bands")
    lookback = max(_to_int(projection_cfg.get("lookback"), 50), 3)
    projection_length = max(_to_int(projection_cfg.get("projectionLength"), 20), 1)
    weight_strength = _to_float(projection_cfg.get("weightStrength")) or 0.0
    confidence_threshold = _to_float(signal_config.get("confidenceThreshold")) or _to_float(confidence_cfg.get("threshold")) or 0.5
    ema_length = max(_to_int(ema_cfg.get("length"), 50), 1)
    volume_lookback = max(_to_int(volume_cfg.get("lookback"), 10), 1)
    atr_length = max(_to_int(atr_cfg.get("atrLength"), 14), 1)
    dynamic_atr_lookback = max(_to_int(atr_cfg.get("dynamicAtrLookback"), 50), 1)
    vol_min = _to_float(atr_cfg.get("volatilityFactorClampMin")) or 0.5
    vol_max = _to_float(atr_cfg.get("volatilityFactorClampMax")) or 2.0
    directions = signal_config.get("directions")
    direction_set = {str(item).strip().lower() for item in directions} if isinstance(directions, Sequence) and not isinstance(directions, (str, bytes)) else {"long", "short"}

    ema_values = _ema(closes, ema_length)
    atr_values = atr_series(highs, lows, closes, atr_length, timestamps=timestamps)
    dynamic_atr_values = atr_series(highs, lows, closes, dynamic_atr_lookback, timestamps=timestamps)
    feature_rows: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []

    for index, row in enumerate(rows):
        close = closes[index]
        open_price = opens[index]
        projected_end, segment_slope, r_squared = weighted_quadratic_projection(
            closes,
            index,
            lookback,
            projection_length,
            weight_strength,
        )
        ema_value = ema_values[index]
        atr = atr_values[index]
        dynamic_atr = dynamic_atr_values[index]
        raw_volatility_factor = (atr / dynamic_atr) if atr is not None and dynamic_atr not in {None, 0.0} else None
        bullish_volume = 0.0
        bearish_volume = 0.0
        for cursor in range(max(0, index - volume_lookback + 1), index + 1):
            cursor_close = closes[cursor]
            cursor_open = opens[cursor]
            if cursor_close is None or cursor_open is None:
                continue
            if cursor_close > cursor_open:
                bullish_volume += volumes[cursor]
            else:
                bearish_volume += volumes[cursor]
        volume_ratio = bullish_volume / bearish_volume if bearish_volume > 0 else (float("inf") if bullish_volume > 0 else 1.0)
        ema_state = "bullish" if close is not None and ema_value is not None and close > ema_value else "bearish"
        feature = {
            "symbol": symbol or row.get("symbol"),
            "barIndex": index,
            "timestamp": _timestamp(timestamps[index]),
            "close": close,
            "open": open_price,
            "high": highs[index],
            "low": lows[index],
            "volume": volumes[index],
            "weighted_quadratic_regression_projection": {
                "projectedEnd": projected_end,
                "segmentSlope": segment_slope,
                "rSquared": r_squared,
            },
            "projection_confidence": {"rSquared": r_squared},
            "ema_trend_filter": {"ema": ema_value, "state": ema_state},
            "volume_delta_confirmation": {
                "bullishVolume": bullish_volume,
                "bearishVolume": bearish_volume,
                "volumeRatio": volume_ratio if math.isfinite(volume_ratio) else 999999.0,
            },
            "atr_confidence_bands": {
                "atr": atr,
                "dynamicAtr": dynamic_atr,
                "rawVolatilityFactor": raw_volatility_factor,
            },
        }
        feature_rows.append(feature)
        if close is None or projected_end is None or segment_slope is None or r_squared is None or raw_volatility_factor is None:
            continue
        volatility_ok = vol_min <= raw_volatility_factor <= vol_max
        if r_squared < confidence_threshold or not volatility_ok:
            continue
        long_ok = (
            "long" in direction_set
            and (projected_end > close or segment_slope > 0)
            and ema_state == "bullish"
            and volume_ratio > 1.0
        )
        short_ok = (
            "short" in direction_set
            and (projected_end < close or segment_slope < 0)
            and ema_state == "bearish"
            and volume_ratio < 1.0
        )
        action = "BUY" if long_ok else "SELL" if short_ok else None
        if action is None:
            continue
        signal = {
            "symbol": symbol or row.get("symbol"),
            "action": action,
            "side": action,
            "timestamp": _timestamp(timestamps[index]),
            "barTime": _timestamp(timestamps[index]),
            "barIndex": index,
            "price": close,
            "entryPrice": close,
            "confidence": r_squared,
            "reason": "quadratic_projection_bias_rules",
            "replaySource": replay_source,
            "features": feature,
        }
        signals.append(signal)
    return QuadraticProjectionEvaluation(feature_rows=feature_rows, signals=signals)
