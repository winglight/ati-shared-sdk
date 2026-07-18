"""Shared indicator calculations for deterministic strategy replay."""

from __future__ import annotations

from datetime import UTC, datetime
from math import sqrt
from typing import Any, Sequence


def wma_series(values: Sequence[float | None], period: int) -> list[float | None]:
    result: list[float | None] = []
    weights = list(range(1, period + 1))
    divisor = float(sum(weights))
    for index in range(len(values)):
        if index + 1 < period:
            result.append(None)
            continue
        window = values[index - period + 1 : index + 1]
        if any(item is None for item in window):
            result.append(None)
            continue
        weighted = sum(float(value) * weight for value, weight in zip(window, weights, strict=False))
        result.append(weighted / divisor)
    return result


def hma_series(values: Sequence[float | None], period: int) -> list[float | None]:
    if period <= 1:
        return [float(value) if value is not None else None for value in values]
    half_period = max(int(period / 2), 1)
    sqrt_period = max(int(sqrt(period)), 1)
    wma_half = wma_series(values, half_period)
    wma_full = wma_series(values, period)
    diff: list[float | None] = []
    for half, full in zip(wma_half, wma_full, strict=False):
        if half is None or full is None:
            diff.append(None)
        else:
            diff.append((2.0 * half) - full)
    return wma_series(diff, sqrt_period)


def rsi_series(values: Sequence[float | None], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) <= period:
        return result
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values[:-1], values[1:], strict=False):
        if previous is None or current is None:
            gains.append(0.0)
            losses.append(0.0)
            continue
        delta = float(current) - float(previous)
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    result[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    for offset, (gain, loss) in enumerate(zip(gains[period:], losses[period:], strict=False), start=period + 1):
        avg_gain = ((avg_gain * (period - 1)) + gain) / float(period)
        avg_loss = ((avg_loss * (period - 1)) + loss) / float(period)
        result[offset] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    return result


def atr_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    period: int,
    *,
    timestamps: Sequence[Any] | None = None,
    interval_seconds: int | None = None,
) -> list[float | None]:
    result: list[float | None] = [None] * len(closes)
    if period <= 0 or len(closes) < period:
        return result
    parsed_timestamps = (
        [parse_timestamp(value) for value in timestamps]
        if timestamps is not None
        else []
    )
    resolved_interval_seconds = interval_seconds
    if resolved_interval_seconds is None and timestamps is not None:
        resolved_interval_seconds = infer_interval_seconds_from_timestamps(timestamps)
    true_ranges: list[float] = []
    previous_close: float | None = None
    previous_timestamp: datetime | None = None
    for index, (high, low, close) in enumerate(zip(highs, lows, closes, strict=False)):
        timestamp = parsed_timestamps[index] if index < len(parsed_timestamps) else None
        if high is None or low is None or close is None:
            true_ranges.append(0.0)
        elif previous_close is None:
            true_ranges.append(float(high) - float(low))
            previous_close = float(close)
            previous_timestamp = timestamp
        else:
            gap_exceeds_interval = False
            if (
                resolved_interval_seconds is not None
                and resolved_interval_seconds > 0
                and resolved_interval_seconds < 86400
                and timestamp is not None
                and previous_timestamp is not None
            ):
                gap_exceeds_interval = (
                    timestamp.astimezone(UTC) - previous_timestamp.astimezone(UTC)
                ).total_seconds() > (resolved_interval_seconds * 2)
            if gap_exceeds_interval:
                true_ranges.append(float(high) - float(low))
            else:
                true_ranges.append(max(float(high) - float(low), abs(float(high) - previous_close), abs(float(low) - previous_close)))
            previous_close = float(close)
            previous_timestamp = timestamp
    initial = sum(true_ranges[:period]) / float(period)
    result[period - 1] = initial
    running = initial
    for index in range(period, len(true_ranges)):
        running = ((running * (period - 1)) + true_ranges[index]) / float(period)
        result[index] = running
    return result


def adx_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    di_len: int,
    adx_smoothing: int,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    length = len(closes)
    plus_di: list[float | None] = [None] * length
    minus_di: list[float | None] = [None] * length
    adx: list[float | None] = [None] * length
    if di_len <= 0 or adx_smoothing <= 0 or length <= di_len:
        return plus_di, minus_di, adx

    tr_values: list[float] = [0.0] * length
    plus_dm_values: list[float] = [0.0] * length
    minus_dm_values: list[float] = [0.0] * length
    for index in range(1, length):
        prev_high = highs[index - 1]
        prev_low = lows[index - 1]
        prev_close = closes[index - 1]
        high = highs[index]
        low = lows[index]
        if None in {prev_high, prev_low, prev_close, high, low}:
            continue
        up_move = float(high) - float(prev_high)
        down_move = float(prev_low) - float(low)
        plus_dm_values[index] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm_values[index] = down_move if down_move > up_move and down_move > 0 else 0.0
        tr_values[index] = max(
            float(high) - float(low),
            abs(float(high) - float(prev_close)),
            abs(float(low) - float(prev_close)),
        )

    tr_smooth = sum(tr_values[1 : di_len + 1])
    plus_dm_smooth = sum(plus_dm_values[1 : di_len + 1])
    minus_dm_smooth = sum(minus_dm_values[1 : di_len + 1])
    dx_values: list[float | None] = [None] * length

    for index in range(di_len, length):
        if index > di_len:
            tr_smooth = tr_smooth - (tr_smooth / float(di_len)) + tr_values[index]
            plus_dm_smooth = plus_dm_smooth - (plus_dm_smooth / float(di_len)) + plus_dm_values[index]
            minus_dm_smooth = minus_dm_smooth - (minus_dm_smooth / float(di_len)) + minus_dm_values[index]
        if tr_smooth <= 0:
            continue
        plus_value = 100.0 * (plus_dm_smooth / tr_smooth)
        minus_value = 100.0 * (minus_dm_smooth / tr_smooth)
        plus_di[index] = plus_value
        minus_di[index] = minus_value
        total = plus_value + minus_value
        if total > 0:
            dx_values[index] = 100.0 * (abs(plus_value - minus_value) / total)

    valid_dx = [value for value in dx_values[di_len:] if value is not None]
    if len(valid_dx) < adx_smoothing:
        return plus_di, minus_di, adx
    first_adx_index = di_len + adx_smoothing - 1
    adx_value = sum(valid_dx[:adx_smoothing]) / float(adx_smoothing)
    adx[first_adx_index] = adx_value
    for index in range(first_adx_index + 1, length):
        dx = dx_values[index]
        if dx is None:
            continue
        adx_value = ((adx_value * (adx_smoothing - 1)) + dx) / float(adx_smoothing)
        adx[index] = adx_value
    return plus_di, minus_di, adx


def percentile_linear(values: Sequence[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * max(0.0, min(percentile, 100.0)) / 100.0
    lower_index = int(rank)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    lower = ordered[lower_index]
    upper = ordered[upper_index]
    fraction = rank - lower_index
    return lower + ((upper - lower) * fraction)


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def infer_interval_seconds_from_timestamps(timestamps: Sequence[Any]) -> int | None:
    parsed = [
        item.astimezone(UTC)
        for item in (parse_timestamp(value) for value in timestamps)
        if item is not None
    ]
    if len(parsed) < 2:
        return None
    deltas = [
        int((current - previous).total_seconds())
        for previous, current in zip(parsed[:-1], parsed[1:], strict=False)
        if int((current - previous).total_seconds()) > 0
    ]
    if not deltas:
        return None
    deltas.sort()
    return deltas[len(deltas) // 2]
