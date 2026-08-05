"""Deterministic multi-timeframe market-regime classification semantics."""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left, bisect_right, insort
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean, pstdev
from typing import Any

from .feature_frame import normalize_feature_frame, parse_utc_timestamp


MARKET_REGIME_VERSION = "market_regime.two_axis.v1"
MARKET_REGIME_VALUES = (
    "RANGE_LOW_VOL",
    "TREND_LOW_VOL",
    "RANGE_HIGH_VOL",
    "TREND_HIGH_VOL",
    "UNKNOWN",
)
TREND_DIRECTION_VALUES = ("UP", "DOWN", "NONE", "UNKNOWN")


class MarketRegimeError(ValueError):
    def __init__(self, message: str, *, code: str, path: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True)
class CompiledMarketRegimeConfig:
    config: Mapping[str, Any]
    config_hash: str
    efficiency_lookback: int
    adx_length: int
    adx_smoothing: int
    regression_lookback: int
    atr_length: int
    realized_volatility_lookback: int
    bandwidth_lookback: int
    percentile_lookback: int
    directionality_weights: Mapping[str, float]
    volatility_weights: Mapping[str, float]
    source_weights: Mapping[str, float]
    trend_enter: float
    trend_exit: float
    high_vol_enter: float
    high_vol_exit: float
    confirm_bars: int
    minimum_hold_bars: int
    uncertain_policy: str
    required_lookback: int


@dataclass(frozen=True)
class MarketRegimeEvaluation:
    feature_rows: list[dict[str, Any]]
    checkpoint: dict[str, Any]
    transition_trace: list[dict[str, Any]]
    stats: dict[str, Any]
    required_warmup: int


def compile_market_regime_config(config: Mapping[str, Any]) -> CompiledMarketRegimeConfig:
    if config.get("version") != MARKET_REGIME_VERSION:
        raise MarketRegimeError(
            "Unsupported market-regime version.",
            code="market_regime_version_unsupported",
            path="config.version",
        )
    directionality = dict(config.get("directionality") or {})
    volatility = dict(config.get("volatility") or {})
    thresholds = dict(config.get("thresholds") or {})
    transition = dict(config.get("transition") or {})
    efficiency_lookback = _positive_int(directionality.get("efficiencyLookback"), 20, "config.directionality.efficiencyLookback")
    adx_length = _positive_int(directionality.get("adxLength"), 14, "config.directionality.adxLength")
    adx_smoothing = _positive_int(directionality.get("adxSmoothing"), 14, "config.directionality.adxSmoothing")
    regression_lookback = _positive_int(directionality.get("regressionLookback"), 30, "config.directionality.regressionLookback")
    atr_length = _positive_int(volatility.get("atrLength"), 14, "config.volatility.atrLength")
    realized_volatility_lookback = _positive_int(
        volatility.get("realizedVolatilityLookback"),
        20,
        "config.volatility.realizedVolatilityLookback",
    )
    bandwidth_lookback = _positive_int(
        volatility.get("bandwidthLookback"),
        20,
        "config.volatility.bandwidthLookback",
    )
    percentile_lookback = _positive_int(
        volatility.get("percentileLookback"),
        200,
        "config.volatility.percentileLookback",
    )
    directionality_weights = _normalized_weights(
        directionality.get("weights"),
        {"efficiencyRatio": 0.35, "adx": 0.25, "slope": 0.25, "regressionR2": 0.15},
        "config.directionality.weights",
    )
    volatility_weights = _normalized_weights(
        volatility.get("weights"),
        {"atrPercentile": 0.50, "realizedVolatilityPercentile": 0.30, "bandwidthPercentile": 0.20},
        "config.volatility.weights",
    )
    source_weights = _normalized_weights(
        config.get("sourceWeights"),
        {"primary": 1.0},
        "config.sourceWeights",
    )
    trend_enter = _unit_float(thresholds.get("trendEnter"), 0.65, "config.thresholds.trendEnter")
    trend_exit = _unit_float(thresholds.get("trendExit"), 0.50, "config.thresholds.trendExit")
    high_vol_enter = _unit_float(thresholds.get("highVolEnter"), 0.70, "config.thresholds.highVolEnter")
    high_vol_exit = _unit_float(thresholds.get("highVolExit"), 0.55, "config.thresholds.highVolExit")
    if trend_enter <= trend_exit:
        raise MarketRegimeError(
            "trendEnter must be greater than trendExit.",
            code="market_regime_threshold_invalid",
            path="config.thresholds",
        )
    if high_vol_enter <= high_vol_exit:
        raise MarketRegimeError(
            "highVolEnter must be greater than highVolExit.",
            code="market_regime_threshold_invalid",
            path="config.thresholds",
        )
    confirm_bars = _positive_int(transition.get("confirmBars"), 3, "config.transition.confirmBars")
    minimum_hold_bars = _positive_int(
        transition.get("minimumHoldBars"),
        5,
        "config.transition.minimumHoldBars",
    )
    uncertain_policy = str(transition.get("uncertainPolicy") or "retain_previous").strip().lower()
    if uncertain_policy not in {"retain_previous", "unknown"}:
        raise MarketRegimeError(
            "uncertainPolicy must be retain_previous or unknown.",
            code="market_regime_transition_invalid",
            path="config.transition.uncertainPolicy",
        )
    required_lookback = max(
        efficiency_lookback + 1,
        adx_length + adx_smoothing,
        regression_lookback,
        atr_length + percentile_lookback - 1,
        realized_volatility_lookback + percentile_lookback,
        bandwidth_lookback + percentile_lookback - 1,
    )
    canonical = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return CompiledMarketRegimeConfig(
        config=dict(config),
        config_hash=hashlib.sha256(canonical.encode()).hexdigest(),
        efficiency_lookback=efficiency_lookback,
        adx_length=adx_length,
        adx_smoothing=adx_smoothing,
        regression_lookback=regression_lookback,
        atr_length=atr_length,
        realized_volatility_lookback=realized_volatility_lookback,
        bandwidth_lookback=bandwidth_lookback,
        percentile_lookback=percentile_lookback,
        directionality_weights=directionality_weights,
        volatility_weights=volatility_weights,
        source_weights=source_weights,
        trend_enter=trend_enter,
        trend_exit=trend_exit,
        high_vol_enter=high_vol_enter,
        high_vol_exit=high_vol_exit,
        confirm_bars=confirm_bars,
        minimum_hold_bars=minimum_hold_bars,
        uncertain_policy=uncertain_policy,
        required_lookback=required_lookback,
    )


def evaluate_market_regime_series(
    primary_rows: Sequence[Mapping[str, Any]],
    context_frames: Mapping[str, Sequence[Mapping[str, Any]]] | Sequence[Sequence[Mapping[str, Any]]],
    config: CompiledMarketRegimeConfig | Mapping[str, Any],
    *,
    checkpoint: Mapping[str, Any] | None = None,
) -> MarketRegimeEvaluation:
    compiled = config if isinstance(config, CompiledMarketRegimeConfig) else compile_market_regime_config(config)
    saved = dict(checkpoint or {})
    if saved and saved.get("configHash") != compiled.config_hash:
        raise MarketRegimeError(
            "Checkpoint config hash mismatch; replay is required.",
            code="market_regime_replay_required",
            path="checkpoint.configHash",
        )
    normalized_context_input = _named_context_frames(context_frames)
    saved_primary_history = [dict(item) for item in saved.get("primaryHistory") or [] if isinstance(item, Mapping)]
    saved_context_history = {
        str(alias): [dict(item) for item in rows if isinstance(item, Mapping)]
        for alias, rows in dict(saved.get("contextHistory") or {}).items()
        if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes))
    }
    normalized_new_primary = normalize_feature_frame(primary_rows)
    if saved.get("lastInputTimestamp") and normalized_new_primary:
        previous = parse_utc_timestamp(saved["lastInputTimestamp"], path="checkpoint.lastInputTimestamp")
        current = parse_utc_timestamp(normalized_new_primary[0]["timestamp"], path="primary[0].timestamp")
        if current <= previous:
            raise MarketRegimeError(
                "Duplicate or out-of-order incremental primary row; replay is required.",
                code="market_regime_replay_required",
                path="primary[0].timestamp",
            )
    primary_combined = normalize_feature_frame([*saved_primary_history, *normalized_new_primary])
    input_offset = len(primary_combined) - len(normalized_new_primary)
    context_combined: dict[str, list[dict[str, Any]]] = {}
    for alias, rows in normalized_context_input.items():
        history = saved_context_history.get(alias, [])
        context_combined[alias] = normalize_feature_frame([*history, *rows])
    for alias, history in saved_context_history.items():
        context_combined.setdefault(alias, normalize_feature_frame(history))
    if len(context_combined) > 4:
        raise MarketRegimeError(
            "At most four context feature frames are supported.",
            code="market_regime_context_limit",
            path="contextFeatures",
        )
    primary_symbols = {str(row.get("symbol") or "") for row in primary_combined}
    if len(primary_symbols) != 1:
        raise MarketRegimeError(
            "Primary frame must contain exactly one symbol.",
            code="market_regime_symbol_mismatch",
            path="primary.symbol",
        )
    primary_symbol = next(iter(primary_symbols))
    for alias, rows in context_combined.items():
        symbols = {str(row.get("symbol") or "") for row in rows}
        if symbols and symbols != {primary_symbol}:
            raise MarketRegimeError(
                "All market-regime inputs must use the same symbol.",
                code="market_regime_symbol_mismatch",
                path=f"contextFeatures.{alias}.symbol",
            )
        if any(row.get("is_closed", row.get("isClosed", True)) is False for row in rows):
            raise MarketRegimeError(
                "Context feature rows must be closed.",
                code="market_regime_context_not_closed",
                path=f"contextFeatures.{alias}",
            )
    primary_metrics = _metric_rows(primary_combined, compiled)
    context_metrics = {alias: _metric_rows(rows, compiled) for alias, rows in context_combined.items()}
    aligned_context = {
        alias: _align_context(primary_combined, rows)
        for alias, rows in context_metrics.items()
    }
    machine = {
        "directionalityState": saved.get("directionalityState", "UNKNOWN"),
        "volatilityState": saved.get("volatilityState", "UNKNOWN"),
        "currentRegime": saved.get("currentRegime", "UNKNOWN"),
        "pendingRegime": saved.get("pendingRegime"),
        "pendingBars": int(saved.get("pendingBars", 0)),
        "barsHeld": int(saved.get("barsHeld", 0)),
    }
    output: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []
    for index in range(input_offset, len(primary_combined)):
        source_values: list[tuple[str, Mapping[str, Any]]] = [("primary", primary_metrics[index])]
        missing_context = False
        for alias, aligned in aligned_context.items():
            matched = aligned[index]
            if matched is None:
                missing_context = True
                continue
            source_values.append((alias, matched))
        if missing_context:
            directionality_score = None
            volatility_score = None
            signed_slope = None
        else:
            directionality_score = _weighted_source_score(
                source_values,
                "directionalityScore",
                compiled.source_weights,
            )
            volatility_score = _weighted_source_score(
                source_values,
                "volatilityScore",
                compiled.source_weights,
            )
            signed_slope = _weighted_source_score(
                source_values,
                "signedSlopeScore",
                compiled.source_weights,
                allow_negative=True,
            )
        next_directionality = _axis_state(
            score=directionality_score,
            current=str(machine["directionalityState"]),
            high_state="TREND",
            low_state="RANGE",
            enter=compiled.trend_enter,
            exit=compiled.trend_exit,
        )
        next_volatility = _axis_state(
            score=volatility_score,
            current=str(machine["volatilityState"]),
            high_state="HIGH",
            low_state="LOW",
            enter=compiled.high_vol_enter,
            exit=compiled.high_vol_exit,
        )
        candidate = _regime(next_directionality, next_volatility)
        if candidate == "UNKNOWN" and compiled.uncertain_policy == "retain_previous":
            candidate = str(machine["currentRegime"])
        previous_regime = str(machine["currentRegime"])
        regime_changed = False
        if candidate != "UNKNOWN" and candidate != previous_regime:
            if machine["pendingRegime"] == candidate:
                machine["pendingBars"] = int(machine["pendingBars"]) + 1
            else:
                machine["pendingRegime"] = candidate
                machine["pendingBars"] = 1
            hold_satisfied = previous_regime == "UNKNOWN" or int(machine["barsHeld"]) >= compiled.minimum_hold_bars
            if int(machine["pendingBars"]) >= compiled.confirm_bars and hold_satisfied:
                machine["currentRegime"] = candidate
                machine["pendingRegime"] = None
                machine["pendingBars"] = 0
                machine["barsHeld"] = 1
                machine["directionalityState"] = next_directionality
                machine["volatilityState"] = next_volatility
                regime_changed = True
                transitions.append(
                    {
                        "timestamp": primary_combined[index]["timestamp"],
                        "from": previous_regime,
                        "to": candidate,
                        "barIndex": index,
                    }
                )
            else:
                machine["barsHeld"] = int(machine["barsHeld"]) + (1 if previous_regime != "UNKNOWN" else 0)
        else:
            machine["pendingRegime"] = None
            machine["pendingBars"] = 0
            if candidate != "UNKNOWN":
                machine["directionalityState"] = next_directionality
                machine["volatilityState"] = next_volatility
            machine["barsHeld"] = int(machine["barsHeld"]) + (1 if previous_regime != "UNKNOWN" else 0)
        current_regime = str(machine["currentRegime"])
        trend_direction = _trend_direction(signed_slope, current_regime)
        confidence = _confidence(directionality_score, volatility_score)
        reasons = _reason_codes(
            directionality_score,
            volatility_score,
            signed_slope,
            compiled,
        )
        row = {
            key: value
            for key, value in primary_combined[index].items()
            if key in {"symbol", "timestamp", "end", "timeframe", "open", "high", "low", "close", "volume", "is_closed", "isClosed"}
        }
        row.update(
            {
                "marketRegime": current_regime,
                "trendDirection": trend_direction,
                "directionalityState": machine["directionalityState"],
                "directionalityScore": directionality_score,
                "volatilityState": machine["volatilityState"],
                "volatilityScore": volatility_score,
                "marketRegimeConfidence": confidence,
                "previousMarketRegime": previous_regime,
                "regimeChanged": regime_changed,
                "regimeBarsHeld": int(machine["barsHeld"]),
                "regimeReasonCodes": reasons,
            }
        )
        output.append(row)
    history_size = compiled.required_lookback
    checkpoint_output = {
        "schemaVersion": "market_regime_checkpoint.v1",
        "configHash": compiled.config_hash,
        "lastInputTimestamp": normalized_new_primary[-1]["timestamp"] if normalized_new_primary else saved.get("lastInputTimestamp"),
        **machine,
        "primaryHistory": primary_combined[-history_size:],
        "contextHistory": {
            alias: rows[-history_size:]
            for alias, rows in context_combined.items()
        },
    }
    counts = {value: 0 for value in MARKET_REGIME_VALUES}
    for row in output:
        counts[str(row["marketRegime"])] += 1
    return MarketRegimeEvaluation(
        feature_rows=output,
        checkpoint=checkpoint_output,
        transition_trace=transitions,
        stats={
            "rows": len(output),
            "transitions": len(transitions),
            "distribution": counts,
            "unknownRows": counts["UNKNOWN"],
            "contextFrames": len(context_combined),
        },
        required_warmup=compiled.required_lookback,
    )


def _named_context_frames(
    context_frames: Mapping[str, Sequence[Mapping[str, Any]]] | Sequence[Sequence[Mapping[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    if isinstance(context_frames, Mapping):
        return {
            str(alias): [dict(item) for item in rows if isinstance(item, Mapping)]
            for alias, rows in context_frames.items()
        }
    return {
        f"context_{index}": [dict(item) for item in rows if isinstance(item, Mapping)]
        for index, rows in enumerate(context_frames)
    }


def _finite_adx_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    length: int,
    smoothing: int,
) -> list[float | None]:
    """Compute a finite-window ADX so checkpoint replay needs bounded history."""
    true_ranges: list[float | None] = [None] * len(closes)
    plus_dm: list[float | None] = [None] * len(closes)
    minus_dm: list[float | None] = [None] * len(closes)
    for index in range(1, len(closes)):
        high = highs[index]
        low = lows[index]
        previous_high = highs[index - 1]
        previous_low = lows[index - 1]
        previous_close = closes[index - 1]
        if None in {high, low, previous_high, previous_low, previous_close}:
            continue
        up_move = float(high) - float(previous_high)
        down_move = float(previous_low) - float(low)
        plus_dm[index] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm[index] = down_move if down_move > up_move and down_move > 0 else 0.0
        true_ranges[index] = max(
            float(high) - float(low),
            abs(float(high) - float(previous_close)),
            abs(float(low) - float(previous_close)),
        )
    dx_values: list[float | None] = [None] * len(closes)
    for index in range(length, len(closes)):
        tr_window = true_ranges[index - length + 1 : index + 1]
        plus_window = plus_dm[index - length + 1 : index + 1]
        minus_window = minus_dm[index - length + 1 : index + 1]
        if any(value is None for value in [*tr_window, *plus_window, *minus_window]):
            continue
        tr_sum = sum(float(value) for value in tr_window)
        if tr_sum <= 0:
            dx_values[index] = 0.0
            continue
        plus_di = 100.0 * sum(float(value) for value in plus_window) / tr_sum
        minus_di = 100.0 * sum(float(value) for value in minus_window) / tr_sum
        denominator = plus_di + minus_di
        dx_values[index] = 0.0 if denominator <= 0 else 100.0 * abs(plus_di - minus_di) / denominator
    output: list[float | None] = [None] * len(closes)
    for index in range(length + smoothing - 1, len(closes)):
        window = dx_values[index - smoothing + 1 : index + 1]
        if any(value is None for value in window):
            continue
        output[index] = fmean(float(value) for value in window)
    return output


def _finite_atr_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    length: int,
) -> list[float | None]:
    """Compute finite-window ATR for deterministic bounded checkpoint replay."""
    true_ranges: list[float | None] = [None] * len(closes)
    for index in range(len(closes)):
        high = highs[index]
        low = lows[index]
        if high is None or low is None:
            continue
        if index == 0 or closes[index - 1] is None:
            true_ranges[index] = float(high) - float(low)
            continue
        previous_close = float(closes[index - 1])
        true_ranges[index] = max(
            float(high) - float(low),
            abs(float(high) - previous_close),
            abs(float(low) - previous_close),
        )
    output: list[float | None] = [None] * len(closes)
    for index in range(length - 1, len(closes)):
        window = true_ranges[index - length + 1 : index + 1]
        if any(value is None for value in window):
            continue
        output[index] = fmean(float(value) for value in window)
    return output


def _metric_rows(
    rows: Sequence[Mapping[str, Any]],
    config: CompiledMarketRegimeConfig,
) -> list[dict[str, Any]]:
    closes = [_number(row.get("close")) for row in rows]
    highs = [_number(row.get("high")) for row in rows]
    lows = [_number(row.get("low")) for row in rows]
    atr_values = _finite_atr_series(highs, lows, closes, config.atr_length)
    adx_values = _finite_adx_series(highs, lows, closes, config.adx_length, config.adx_smoothing)
    efficiency = _efficiency_ratio_series(closes, config.efficiency_lookback)
    slopes, regression_r2 = _regression_series(closes, config.regression_lookback)
    normalized_slopes: list[float | None] = []
    signed_slope_scores: list[float | None] = []
    for slope, atr in zip(slopes, atr_values, strict=True):
        if slope is None or atr is None or atr <= 0:
            normalized_slopes.append(None)
            signed_slope_scores.append(None)
            continue
        signed = (slope * config.regression_lookback) / (atr * 3.0)
        signed_slope_scores.append(_clamp(signed, -1.0, 1.0))
        normalized_slopes.append(_clamp(abs(signed), 0.0, 1.0))
    normalized_adx = [None if value is None else _clamp(value / 50.0, 0.0, 1.0) for value in adx_values]
    atr_relative = [
        None if atr is None or close is None or close == 0 else abs(atr / close)
        for atr, close in zip(atr_values, closes, strict=True)
    ]
    realized = _realized_volatility_series(closes, config.realized_volatility_lookback)
    bandwidth = _bandwidth_series(closes, config.bandwidth_lookback)
    atr_percentile = _rolling_percentile_rank(atr_relative, config.percentile_lookback)
    realized_percentile = _rolling_percentile_rank(realized, config.percentile_lookback)
    bandwidth_percentile = _rolling_percentile_rank(bandwidth, config.percentile_lookback)
    output: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        directionality_score = _weighted_components(
            {
                "efficiencyRatio": efficiency[index],
                "adx": normalized_adx[index],
                "slope": normalized_slopes[index],
                "regressionR2": regression_r2[index],
            },
            config.directionality_weights,
        )
        volatility_score = _weighted_components(
            {
                "atrPercentile": atr_percentile[index],
                "realizedVolatilityPercentile": realized_percentile[index],
                "bandwidthPercentile": bandwidth_percentile[index],
            },
            config.volatility_weights,
        )
        output.append(
            {
                **dict(row),
                "directionalityScore": directionality_score,
                "volatilityScore": volatility_score,
                "signedSlopeScore": signed_slope_scores[index],
                "efficiencyRatio": efficiency[index],
                "normalizedAdx": normalized_adx[index],
                "normalizedSlope": normalized_slopes[index],
                "regressionR2": regression_r2[index],
                    "atrPercentile": atr_percentile[index],
                    "realizedVolatilityPercentile": realized_percentile[index],
                    "bandwidthPercentile": bandwidth_percentile[index],
                }
            )
    return output


def _align_context(
    primary_rows: Sequence[Mapping[str, Any]],
    context_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any] | None]:
    ordered = sorted(context_rows, key=_row_time)
    times = [_row_time(row) for row in ordered]
    output: list[dict[str, Any] | None] = []
    for primary in primary_rows:
        position = bisect_right(times, _row_time(primary)) - 1
        output.append(dict(ordered[position]) if position >= 0 else None)
    return output


def _row_time(row: Mapping[str, Any]) -> Any:
    value = row.get("end") or row.get("timestamp")
    return parse_utc_timestamp(value, path="row.end")


def _weighted_source_score(
    values: Sequence[tuple[str, Mapping[str, Any]]],
    field: str,
    source_weights: Mapping[str, float],
    *,
    allow_negative: bool = False,
) -> float | None:
    weighted = 0.0
    total = 0.0
    for alias, row in values:
        value = _number(row.get(field))
        if value is None:
            continue
        timeframe = str(row.get("timeframe") or row.get("interval") or "")
        weight = source_weights.get(alias, source_weights.get(timeframe, source_weights.get("context", 1.0)))
        if alias == "primary":
            weight = source_weights.get("primary", weight)
        if weight <= 0:
            continue
        weighted += value * weight
        total += weight
    if total <= 0:
        return None
    score = weighted / total
    return _clamp(score, -1.0 if allow_negative else 0.0, 1.0)


def _weighted_components(values: Mapping[str, float | None], weights: Mapping[str, float]) -> float | None:
    if any(values.get(name) is None for name, weight in weights.items() if weight > 0):
        return None
    return _clamp(
        sum(float(values[name]) * weight for name, weight in weights.items() if weight > 0),
        0.0,
        1.0,
    )


def _efficiency_ratio_series(values: Sequence[float | None], lookback: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    for index in range(lookback, len(values)):
        window = values[index - lookback : index + 1]
        if any(value is None for value in window):
            continue
        movement = abs(float(window[-1]) - float(window[0]))
        path = sum(abs(float(current) - float(previous)) for previous, current in zip(window[:-1], window[1:], strict=True))
        output[index] = 0.0 if path <= 0 else _clamp(movement / path, 0.0, 1.0)
    return output


def _regression_series(
    values: Sequence[float | None],
    lookback: int,
) -> tuple[list[float | None], list[float | None]]:
    slopes: list[float | None] = [None] * len(values)
    r_squared: list[float | None] = [None] * len(values)
    xs = list(range(lookback))
    mean_x = fmean(xs)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    for index in range(lookback - 1, len(values)):
        window = values[index - lookback + 1 : index + 1]
        if any(value is None for value in window):
            continue
        ys = [float(value) for value in window]
        mean_y = fmean(ys)
        slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / denominator
        fitted = [mean_y + slope * (x - mean_x) for x in xs]
        total = sum((y - mean_y) ** 2 for y in ys)
        residual = sum((y - estimate) ** 2 for y, estimate in zip(ys, fitted, strict=True))
        slopes[index] = slope
        r_squared[index] = 1.0 if total <= 0 else _clamp(1.0 - (residual / total), 0.0, 1.0)
    return slopes, r_squared


def _realized_volatility_series(values: Sequence[float | None], lookback: int) -> list[float | None]:
    returns: list[float | None] = [None]
    for previous, current in zip(values[:-1], values[1:], strict=True):
        if previous is None or current is None or previous <= 0 or current <= 0:
            returns.append(None)
        else:
            returns.append(math.log(current / previous))
    output: list[float | None] = [None] * len(values)
    for index in range(lookback, len(values)):
        window = returns[index - lookback + 1 : index + 1]
        if any(value is None for value in window):
            continue
        output[index] = pstdev(float(value) for value in window)
    return output


def _bandwidth_series(values: Sequence[float | None], lookback: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    for index in range(lookback - 1, len(values)):
        window = values[index - lookback + 1 : index + 1]
        if any(value is None for value in window):
            continue
        numeric = [float(value) for value in window]
        mean = fmean(numeric)
        if mean != 0:
            output[index] = (4.0 * pstdev(numeric)) / abs(mean)
    return output


def _rolling_percentile_rank(values: Sequence[float | None], lookback: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    if lookback <= 0:
        return output
    ordered: list[float] = []
    missing = 0
    for index, raw_value in enumerate(values):
        if raw_value is None:
            missing += 1
        else:
            insort(ordered, float(raw_value))
        if index >= lookback:
            expired = values[index - lookback]
            if expired is None:
                missing -= 1
            else:
                position = bisect_left(ordered, float(expired))
                if position < len(ordered):
                    ordered.pop(position)
        if index < lookback - 1 or missing or raw_value is None:
            continue
        current = float(raw_value)
        lower = bisect_left(ordered, current)
        equal = bisect_right(ordered, current) - lower
        output[index] = _clamp((lower + (0.5 * equal)) / lookback, 0.0, 1.0)
    return output


def _axis_state(
    *,
    score: float | None,
    current: str,
    high_state: str,
    low_state: str,
    enter: float,
    exit: float,
) -> str:
    if score is None:
        return "UNKNOWN"
    if current == high_state:
        return low_state if score <= exit else high_state
    if current == low_state:
        return high_state if score >= enter else low_state
    if score >= enter:
        return high_state
    if score <= exit:
        return low_state
    return "UNKNOWN"


def _regime(directionality: str, volatility: str) -> str:
    mapping = {
        ("RANGE", "LOW"): "RANGE_LOW_VOL",
        ("TREND", "LOW"): "TREND_LOW_VOL",
        ("RANGE", "HIGH"): "RANGE_HIGH_VOL",
        ("TREND", "HIGH"): "TREND_HIGH_VOL",
    }
    return mapping.get((directionality, volatility), "UNKNOWN")


def _trend_direction(signed_slope: float | None, regime: str) -> str:
    if not regime.startswith("TREND") or signed_slope is None:
        return "NONE" if regime != "UNKNOWN" else "UNKNOWN"
    if signed_slope > 0.05:
        return "UP"
    if signed_slope < -0.05:
        return "DOWN"
    return "NONE"


def _confidence(directionality: float | None, volatility: float | None) -> float:
    if directionality is None or volatility is None:
        return 0.0
    return _clamp(min(abs(directionality - 0.5), abs(volatility - 0.5)) * 2.0, 0.0, 1.0)


def _reason_codes(
    directionality: float | None,
    volatility: float | None,
    signed_slope: float | None,
    config: CompiledMarketRegimeConfig,
) -> list[str]:
    reasons: list[str] = []
    if directionality is None or volatility is None:
        return ["INSUFFICIENT_WARMUP_OR_CONTEXT"]
    reasons.append("DIRECTIONALITY_ABOVE_TREND_ENTER" if directionality >= config.trend_enter else "DIRECTIONALITY_BELOW_TREND_ENTER")
    reasons.append("VOLATILITY_ABOVE_HIGH_ENTER" if volatility >= config.high_vol_enter else "VOLATILITY_BELOW_HIGH_ENTER")
    if signed_slope is not None:
        reasons.append("POSITIVE_SLOPE" if signed_slope > 0 else "NEGATIVE_SLOPE" if signed_slope < 0 else "FLAT_SLOPE")
    return reasons


def _normalized_weights(value: Any, default: Mapping[str, float], path: str) -> dict[str, float]:
    raw = dict(value) if isinstance(value, Mapping) else dict(default)
    weights: dict[str, float] = {}
    for name, weight in raw.items():
        numeric = _number(weight)
        if numeric is None or numeric < 0:
            raise MarketRegimeError("Weights must be non-negative numbers.", code="market_regime_weight_invalid", path=f"{path}.{name}")
        weights[str(name)] = numeric
    total = sum(weights.values())
    if total <= 0:
        raise MarketRegimeError("At least one weight must be positive.", code="market_regime_weight_invalid", path=path)
    return {name: weight / total for name, weight in weights.items()}


def _positive_int(value: Any, default: int, path: str) -> int:
    try:
        parsed = int(default if value is None else value)
    except (TypeError, ValueError) as exc:
        raise MarketRegimeError("Expected a positive integer.", code="market_regime_config_invalid", path=path) from exc
    if parsed < 1:
        raise MarketRegimeError("Expected a positive integer.", code="market_regime_config_invalid", path=path)
    return parsed


def _unit_float(value: Any, default: float, path: str) -> float:
    numeric = _number(default if value is None else value)
    if numeric is None or not 0.0 <= numeric <= 1.0:
        raise MarketRegimeError("Expected a number between 0 and 1.", code="market_regime_config_invalid", path=path)
    return numeric


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))
