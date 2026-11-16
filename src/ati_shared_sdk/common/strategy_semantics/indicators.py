"""Shared indicator calculations for deterministic strategy replay."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from datetime import UTC, datetime, time, timedelta
import math
from math import sqrt
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo


def wma_series(values: Sequence[float | None], period: int, *, state: dict[str, Any] | None = None) -> list[float | None]:
    """Linearly weighted rolling mean with O(n) total updates."""
    period = max(int(period), 1)
    result: list[float | None] = []
    checkpoint = state or {}
    if checkpoint and (set(checkpoint) != {"schema", "period", "window", "running_sum", "weighted_sum"}
                       or checkpoint.get("schema") != "weighted_mean.v1"
                       or type(checkpoint.get("period")) is not int or checkpoint.get("period") != period):
        raise ValueError("wma_replay_identity_changed")
    saved_window = checkpoint.get("window", [])
    if (not isinstance(saved_window, list) or len(saved_window) > period
            or any(type(v) not in (int, float) for v in saved_window)
            or any(type(checkpoint.get(k, 0.0)) not in (int, float) for k in ("running_sum", "weighted_sum"))):
        raise ValueError("wma_replay_state_invalid")
    window: deque[float] = deque(saved_window)
    running_sum = checkpoint.get("running_sum", 0.0)
    weighted_sum = checkpoint.get("weighted_sum", 0.0)
    divisor = period * (period + 1) / 2.0
    for raw_value in values:
        if raw_value is None:
            window.clear()
            running_sum = weighted_sum = 0.0
            result.append(None)
            continue
        value = float(raw_value)
        if len(window) == period:
            previous_sum = running_sum
            oldest = window.popleft()
            weighted_sum -= previous_sum
            running_sum -= oldest
        weighted_sum += (len(window) + 1) * value
        window.append(value)
        running_sum += value
        result.append(weighted_sum / divisor if len(window) == period else None)
    if state is not None and len(values) > 0:
        state.clear()
        state.update(schema="weighted_mean.v1", period=period, window=list(window),
                     running_sum=running_sum, weighted_sum=weighted_sum)
    return result


def ema_series(values: Sequence[float | None], period: int, *, state: dict[str, Any] | None = None) -> list[float | None]:
    result: list[float | None] = []
    alpha = 2.0 / (max(int(period), 1) + 1.0)
    previous: float | None = state.get("previous") if state is not None else None
    for value in values:
        if value is None:
            result.append(None)
            continue
        previous = float(value) if previous is None else alpha * float(value) + (1.0 - alpha) * previous
        result.append(previous)
    if state is not None:
        state["previous"] = previous
    return result


def sma_series(
    values: Sequence[float | None], period: int, *, state: dict[str, Any] | None = None
) -> list[float | None]:
    """Complete-window mean, optionally continuing from a bounded source tail."""
    period = max(int(period), 1)
    result: list[float | None] = []
    if len(values) == 0:
        return result
    window = deque(state.get("tail", []) if state is not None else (), maxlen=period)
    for value in values:
        window.append(value)
        if len(window) < period or any(value is None for value in window):
            result.append(None)
        else:
            # Re-sum the original ordered window. A sliding floating-point sum
            # would change canonical batch results through rounding drift.
            result.append(sum(float(value) for value in window) / period)
    if state is not None:
        state["tail"] = list(window)[-(period - 1) :] if period > 1 else []
    return result


def rolling_std_series(values: Sequence[float | None], period: int) -> list[float | None]:
    means = sma_series(values, period)
    result: list[float | None] = []
    for index, mean in enumerate(means):
        window = values[max(0, index - period + 1) : index + 1]
        if mean is None or len(window) < period or any(value is None for value in window):
            result.append(None)
            continue
        variance = sum((float(value) - mean) ** 2 for value in window) / period
        result.append(math.sqrt(variance))
    return result


def linear_regression_series(
    values: Sequence[float | None], period: int, *, state: dict[str, Any] | None = None
) -> tuple[list[float | None], list[float | None], list[float | None], list[float | None], list[float | None]]:
    period = max(int(period), 2)
    fitted: list[float | None] = []
    slopes: list[float | None] = []
    intercepts: list[float | None] = []
    r_squared: list[float | None] = []
    correlations: list[float | None] = []
    checkpoint = state or {}
    if checkpoint and (set(checkpoint) != {"schema", "period", "window", "origin", "updates_since_rebase", "sum_y", "sum_y2", "sum_xy"}
            or checkpoint.get("schema") != "linear_regression.v1"
            or type(checkpoint.get("period")) is not int or checkpoint.get("period") != period):
        raise ValueError("linear_regression_replay_identity_changed")
    saved_window = checkpoint.get("window", [])
    updates_since_rebase = checkpoint.get("updates_since_rebase", 0)
    if (not isinstance(saved_window, list) or len(saved_window) > period
            or any(type(v) not in (int, float) for v in saved_window)
            or type(updates_since_rebase) is not int or not 0 <= updates_since_rebase < period
            or (len(saved_window) < period and updates_since_rebase != len(saved_window))
            or any(type(checkpoint.get(k, 0.0)) not in (int, float) for k in ("origin", "sum_y", "sum_y2", "sum_xy"))):
        raise ValueError("linear_regression_replay_state_invalid")
    window: deque[float] = deque(saved_window)
    origin = checkpoint.get("origin", 0.0)
    # Accumulate offsets rather than prices. Periodic rebasing bounds rounding
    # drift independently of the history length, with O(n) amortized work.
    sum_y, sum_y2, sum_xy = (checkpoint.get(k, 0.0) for k in ("sum_y", "sum_y2", "sum_xy"))
    sum_x = period * (period - 1) / 2.0
    sum_x2 = period * (period - 1) * (2 * period - 1) / 6.0
    denominator = period * sum_x2 - sum_x * sum_x
    for raw_value in values:
        if raw_value is None:
            window.clear()
            sum_y = sum_y2 = sum_xy = 0.0
            updates_since_rebase = 0
        else:
            value = float(raw_value)
            if not window:
                origin = value
            if len(window) == period:
                previous_sum_y = sum_y
                oldest = window.popleft() - origin
                sum_xy -= previous_sum_y - oldest
                sum_y -= oldest
                sum_y2 -= oldest * oldest
            offset = value - origin
            sum_xy += len(window) * offset
            window.append(value)
            sum_y += offset
            sum_y2 += offset * offset
            updates_since_rebase += 1
            if len(window) == period and updates_since_rebase >= period:
                origin = window[0]
                offsets = [item - origin for item in window]
                sum_y = math.fsum(offsets)
                sum_y2 = math.fsum(item * item for item in offsets)
                sum_xy = math.fsum(index * item for index, item in enumerate(offsets))
                updates_since_rebase = 0
        if len(window) < period:
            fitted.append(None)
            slopes.append(None)
            intercepts.append(None)
            r_squared.append(None)
            correlations.append(None)
            continue
        slope = (period * sum_xy - sum_x * sum_y) / denominator
        centered_intercept = (sum_y - slope * sum_x) / period
        intercept = origin + centered_intercept
        variance_y = period * sum_y2 - sum_y * sum_y
        covariance = period * sum_xy - sum_x * sum_y
        correlation = covariance / math.sqrt(denominator * variance_y) if variance_y > 0 else 0.0
        fitted.append(origin + (centered_intercept + slope * (period - 1)))
        slopes.append(slope)
        intercepts.append(intercept)
        r_squared.append(max(0.0, min(1.0, correlation * correlation)))
        correlations.append(max(-1.0, min(1.0, correlation)))
    if state is not None and len(values) > 0:
        state.clear()
        state.update(schema="linear_regression.v1", period=period, window=list(window), origin=origin,
                     updates_since_rebase=updates_since_rebase, sum_y=sum_y, sum_y2=sum_y2, sum_xy=sum_xy)
    return fitted, slopes, intercepts, r_squared, correlations


def macd_series(
    values: Sequence[float | None], fast_length: int, slow_length: int, signal_length: int,
    *, state: dict[str, Any] | None = None,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    fast = ema_series(values, fast_length, state=state.setdefault("fast", {}) if state is not None else None)
    slow = ema_series(values, slow_length, state=state.setdefault("slow", {}) if state is not None else None)
    macd = [
        None if fast_value is None or slow_value is None else fast_value - slow_value
        for fast_value, slow_value in zip(fast, slow, strict=False)
    ]
    signal = ema_series(macd, signal_length, state=state.setdefault("signal", {}) if state is not None else None)
    histogram = [
        None if macd_value is None or signal_value is None else macd_value - signal_value
        for macd_value, signal_value in zip(macd, signal, strict=False)
    ]
    return macd, signal, histogram


def bollinger_band_series(
    values: Sequence[float | None], period: int, multiplier: float
) -> tuple[list[float | None], list[float | None], list[float | None], list[float | None]]:
    middle = sma_series(values, period)
    deviation = rolling_std_series(values, period)
    upper: list[float | None] = []
    lower: list[float | None] = []
    bandwidth: list[float | None] = []
    for baseline, spread in zip(middle, deviation, strict=False):
        if baseline is None or spread is None:
            upper.append(None)
            lower.append(None)
            bandwidth.append(None)
            continue
        upper_value = baseline + multiplier * spread
        lower_value = baseline - multiplier * spread
        upper.append(upper_value)
        lower.append(lower_value)
        bandwidth.append(None if baseline == 0 else (upper_value - lower_value) / abs(baseline))
    return middle, upper, lower, bandwidth


def relative_volume_series(
    volumes: Sequence[float | None], period: int
) -> tuple[list[float | None], list[float | None]]:
    average = sma_series(volumes, period)
    relative = [
        None if value is None or baseline in (None, 0) else float(value) / float(baseline)
        for value, baseline in zip(volumes, average, strict=False)
    ]
    return relative, average


def cci_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    period: int,
) -> list[float | None]:
    typical = [
        None if high is None or low is None or close is None else (high + low + close) / 3.0
        for high, low, close in zip(highs, lows, closes, strict=False)
    ]
    result: list[float | None] = []
    for index in range(len(typical)):
        window = typical[max(0, index - period + 1) : index + 1]
        if len(window) < period or any(value is None for value in window):
            result.append(None)
            continue
        mean = sum(float(value) for value in window) / period
        mean_deviation = sum(abs(float(value) - mean) for value in window) / period
        result.append(0.0 if mean_deviation == 0 else (float(typical[index]) - mean) / (0.015 * mean_deviation))
    return result


def wavetrend_series(
    source: Sequence[float | None], channel_length: int, average_length: int, *, state: dict[str, Any] | None = None
) -> list[float | None]:
    staged = deepcopy(state) if state is not None else None
    if staged and (set(staged) != {"schema", "channel_length", "average_length", "esa", "deviation", "average"}
            or staged.get("schema") != "wavetrend.v1"
            or type(staged.get("channel_length")) is not int or type(staged.get("average_length")) is not int
            or staged.get("channel_length") != channel_length
            or staged.get("average_length") != average_length
            or any(not isinstance(staged.get(k), dict) or set(staged[k]) - {"previous"}
                   or ("previous" in staged[k] and staged[k]["previous"] is not None
                       and type(staged[k]["previous"]) not in (int, float)) for k in ("esa", "deviation", "average"))):
        raise ValueError("wavetrend_replay_state_invalid")
    if staged is not None and not staged:
        staged.update(schema="wavetrend.v1", channel_length=channel_length, average_length=average_length,
                      esa={}, deviation={}, average={})
    esa = ema_series(source, channel_length, state=staged["esa"] if staged is not None else None)
    deviation = ema_series(
        [
            None if value is None or baseline is None else abs(value - baseline)
            for value, baseline in zip(source, esa, strict=False)
        ],
        channel_length, state=staged["deviation"] if staged is not None else None,
    )
    ci = [
        None if value is None or baseline is None or spread in (None, 0) else (value - baseline) / (0.015 * spread)
        for value, baseline, spread in zip(source, esa, deviation, strict=False)
    ]
    result = ema_series(ci, average_length, state=staged["average"] if staged is not None else None)
    if state is not None and len(source) > 0:
        state.clear()
        state.update(staged)
    return result


def bullish_bearish_candle_volume_ratio_series(
    opens: Sequence[float | None],
    closes: Sequence[float | None],
    volumes: Sequence[float | None],
    lookback: int,
    zero_volume_fallback: float,
) -> list[float]:
    result: list[float] = []
    for index in range(len(closes)):
        bullish_volume = 0.0
        bearish_volume = 0.0
        for cursor in range(max(0, index - lookback + 1), index + 1):
            if closes[cursor] is None or opens[cursor] is None:
                continue
            volume = float(volumes[cursor] or 0.0)
            if float(closes[cursor]) > float(opens[cursor]):
                bullish_volume += volume
            elif float(closes[cursor]) < float(opens[cursor]):
                bearish_volume += volume
        denominator = bullish_volume + bearish_volume
        result.append(bullish_volume / denominator if denominator > 0 else zero_volume_fallback)
    return result


def session_vwap_series(
    rows: Sequence[Mapping[str, Any]],
    *,
    price_source: str,
    session_timezone: str,
    reset_time: str,
    state: dict[str, Any] | None = None,
) -> list[float | None]:
    try:
        timezone = ZoneInfo(session_timezone)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Unknown sessionTimezone `{session_timezone}`.") from exc
    try:
        parsed_reset_time = time.fromisoformat(reset_time)
    except ValueError as exc:
        raise ValueError("resetTime must use `HH:MM:SS`.") from exc
    if len(reset_time) != 8 or reset_time.count(":") != 2 or parsed_reset_time.tzinfo is not None:
        raise ValueError("resetTime must use local wall-clock `HH:MM:SS`.")

    result: list[float | None] = []
    checkpoint = state if state is not None else {}
    identity = [price_source, session_timezone, reset_time]
    if checkpoint.setdefault("identity", identity) != identity:
        raise ValueError("session_vwap checkpoint parameters changed.")
    active_session = checkpoint.get("session")
    cumulative_price_volume = checkpoint.get("priceVolume", 0.0)
    cumulative_volume = checkpoint.get("volume", 0.0)
    for row in rows:
        timestamp = parse_timestamp(row.get("timestamp") or row.get("time") or row.get("end") or row.get("start"))
        if timestamp is None:
            raise ValueError("session_vwap requires a valid timestamp on every market bar.")
        local_timestamp = timestamp.astimezone(timezone)
        session_date = local_timestamp.date()
        if local_timestamp.time().replace(tzinfo=None) < parsed_reset_time:
            session_date -= timedelta(days=1)
        session_key = session_date.isoformat()
        if session_key != active_session:
            active_session = session_key
            cumulative_price_volume = 0.0
            cumulative_volume = 0.0
        volume = _number(row.get("volume"))
        if price_source == "close":
            price = _number(row.get("close"))
        else:
            high, low, close = _number(row.get("high")), _number(row.get("low")), _number(row.get("close"))
            price = (high + low + close) / 3.0 if high is not None and low is not None and close is not None else None
        if price is not None and volume is not None and volume > 0:
            cumulative_price_volume += price * volume
            cumulative_volume += volume
        result.append(cumulative_price_volume / cumulative_volume if cumulative_volume > 0 else None)
    if state is not None:
        state.update(session=active_session, priceVolume=cumulative_price_volume, volume=cumulative_volume)
    return result


def lorentzian_classification_series(
    closes: Sequence[float | None],
    features: Sequence[Sequence[float | None]],
    *,
    neighbors_count: int,
    max_bars_back: int,
    prediction_horizon: int,
    chronological_spacing: int,
) -> tuple[list[float | None], list[int | None]]:
    predictions: list[float | None] = []
    signals: list[int | None] = []
    spacing = max(chronological_spacing, 1)
    for index in range(len(closes)):
        current = [series[index] for series in features]
        if closes[index] is None or any(value is None for value in current):
            predictions.append(None)
            signals.append(None)
            continue
        first = max(0, index - max(max_bars_back, 1))
        candidates: list[tuple[float, int]] = []
        for history_index in range(first, index - prediction_horizon + 1):
            if (index - history_index) % spacing:
                continue
            before, after = closes[history_index], closes[history_index + prediction_horizon]
            historical = [series[history_index] for series in features]
            if before is None or after is None or any(value is None for value in historical):
                continue
            label = 1 if after > before else -1 if after < before else 0
            distance = sum(math.log1p(abs(float(value) - float(previous))) for value, previous in zip(current, historical, strict=False))
            candidates.append((distance, label))
        if not candidates:
            predictions.append(None)
            signals.append(None)
            continue
        nearest = sorted(candidates, key=lambda item: item[0])[: max(neighbors_count, 1)]
        prediction = float(sum(label for _, label in nearest))
        predictions.append(prediction)
        signals.append(1 if prediction > 0 else -1 if prediction < 0 else 0)
    return predictions, signals


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def hma_series(values: Sequence[float | None], period: int, *, state: dict[str, Any] | None = None) -> list[float | None]:
    if state and (state.get("schema") != "hull_mean.v1" or state.get("period") != period):
        raise ValueError("hma_replay_identity_changed")
    if period <= 1:
        return [float(value) if value is not None else None for value in values]
    staged = deepcopy(state) if state is not None else None
    if staged and (set(staged) != {"schema", "period", "half", "full", "difference"}
                   or type(staged.get("period")) is not int
                   or staged.get("schema") != "hull_mean.v1" or staged.get("period") != period
                   or any(not isinstance(staged.get(k), dict) for k in ("half", "full", "difference"))):
        raise ValueError("hma_replay_state_invalid")
    if staged is not None and not staged:
        staged.update(schema="hull_mean.v1", period=period, half={}, full={}, difference={})
    half_period = max(int(period / 2), 1)
    sqrt_period = max(int(sqrt(period)), 1)
    wma_half = wma_series(values, half_period, state=staged["half"] if staged is not None else None)
    wma_full = wma_series(values, period, state=staged["full"] if staged is not None else None)
    diff: list[float | None] = []
    for half, full in zip(wma_half, wma_full, strict=False):
        if half is None or full is None:
            diff.append(None)
        else:
            diff.append((2.0 * half) - full)
    result = wma_series(diff, sqrt_period, state=staged["difference"] if staged is not None else None)
    if state is not None and len(values) > 0:
        state.clear()
        state.update(staged)
    return result


def rsi_series(
    values: Sequence[float | None], period: int, *, state: dict[str, Any] | None = None
) -> list[float | None]:
    """Wilder RSI with the same seed and recurrence in batch and continuation."""
    result: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) == 0 or (state is None and len(values) <= period):
        return result
    checkpoint = state if state is not None else {}
    source_observed = checkpoint.get("source_observed", False)
    previous = checkpoint.get("previous")
    # Copies keep a failed call from mutating a caller's partially filled seed.
    gains = list(checkpoint.get("seed_gains", []))
    losses = list(checkpoint.get("seed_losses", []))
    avg_gain = checkpoint.get("avg_gain")
    avg_loss = checkpoint.get("avg_loss")
    for index, current in enumerate(values):
        if not source_observed:
            # An initial null is an observed source row, not an absent row.
            previous, source_observed = current, True
            continue
        if previous is None or current is None:
            gain = loss = 0.0
        else:
            delta = float(current) - float(previous)
            gain, loss = max(delta, 0.0), max(-delta, 0.0)
        previous = current
        if avg_gain is None:
            gains.append(gain)
            losses.append(loss)
            if len(gains) < period:
                continue
            # Preserve sum(seed) rather than accumulating a running seed sum;
            # Python's sum may use compensated arithmetic on some runtimes.
            avg_gain = sum(gains) / float(period)
            avg_loss = sum(losses) / float(period)
            gains, losses = [], []
        else:
            avg_gain = ((avg_gain * (period - 1)) + gain) / float(period)
            avg_loss = ((avg_loss * (period - 1)) + loss) / float(period)
        result[index] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    if state is not None:
        state.update(source_observed=source_observed, previous=previous,
                     seed_gains=gains, seed_losses=losses, avg_gain=avg_gain, avg_loss=avg_loss)
    return result


def atr_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    period: int,
    *,
    timestamps: Sequence[Any] | None = None,
    interval_seconds: int | None = None,
    state: dict[str, Any] | None = None,
) -> list[float | None]:
    result: list[float | None] = [None] * len(closes)
    if period <= 0 or (state is None and len(closes) < period):
        return result
    parsed_timestamps = ([parse_timestamp(value) for value in timestamps]
                         if timestamps is not None else [])
    resolved_interval_seconds = interval_seconds
    if resolved_interval_seconds is None and timestamps is not None:
        resolved_interval_seconds = infer_interval_seconds_from_timestamps(timestamps)
    checkpoint = state if state is not None else {}
    previous_close = checkpoint.get("previous_close")
    previous_timestamp = checkpoint.get("previous_timestamp")
    seed = checkpoint.get("seed", [])
    running = checkpoint.get("running")
    for index, (high, low, close) in enumerate(zip(highs, lows, closes, strict=False)):
        timestamp = parsed_timestamps[index] if index < len(parsed_timestamps) else None
        if high is None or low is None or close is None:
            true_range = 0.0
        elif previous_close is None:
            true_range = float(high) - float(low)
            previous_close, previous_timestamp = float(close), timestamp
        else:
            gap_exceeds_interval = (
                resolved_interval_seconds is not None and 0 < resolved_interval_seconds < 86400
                and timestamp is not None and previous_timestamp is not None
                and (timestamp.astimezone(UTC) - previous_timestamp.astimezone(UTC)).total_seconds()
                    > resolved_interval_seconds * 2
            )
            true_range = (float(high) - float(low) if gap_exceeds_interval else
                max(float(high) - float(low), abs(float(high) - previous_close), abs(float(low) - previous_close)))
            previous_close, previous_timestamp = float(close), timestamp
        if running is None:
            seed.append(true_range)
            if len(seed) == period:
                running = sum(seed) / float(period)
                seed = []
        else:
            running = ((running * (period - 1)) + true_range) / float(period)
        result[index] = running
    if state is not None:
        state.update(previous_close=previous_close, previous_timestamp=previous_timestamp,
                     seed=seed, running=running)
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

    # Only the original DI seed needs retained TR/DM values. The three public
    # result arrays also suffice to recover DX, including the legacy nominal
    # ADX backfill when early DX values are absent.
    seeds = ([0.0] * di_len, [0.0] * di_len, [0.0] * di_len)
    for index in range(1, length):
        prev_high = highs[index - 1]
        prev_low = lows[index - 1]
        prev_close = closes[index - 1]
        high = highs[index]
        low = lows[index]
        tr_value = plus_dm = minus_dm = 0.0
        if None not in {prev_high, prev_low, prev_close, high, low}:
            up_move = float(high) - float(prev_high)
            down_move = float(prev_low) - float(low)
            plus_dm = up_move if up_move > down_move and up_move > 0 else 0.0
            minus_dm = down_move if down_move > up_move and down_move > 0 else 0.0
            tr_value = max(
                float(high) - float(low),
                abs(float(high) - float(prev_close)),
                abs(float(low) - float(prev_close)),
            )
        if index <= di_len:
            for seed, value in zip(seeds, (tr_value, plus_dm, minus_dm)):
                seed[index - 1] = value
            if index < di_len:
                continue
            tr_smooth, plus_dm_smooth, minus_dm_smooth = (sum(seed) for seed in seeds)
            seeds = ([], [], [])
        else:
            tr_smooth = tr_smooth - (tr_smooth / float(di_len)) + tr_value
            plus_dm_smooth = plus_dm_smooth - (plus_dm_smooth / float(di_len)) + plus_dm
            minus_dm_smooth = minus_dm_smooth - (minus_dm_smooth / float(di_len)) + minus_dm
        if tr_smooth <= 0:
            continue
        plus_value = 100.0 * (plus_dm_smooth / tr_smooth)
        minus_value = 100.0 * (minus_dm_smooth / tr_smooth)
        plus_di[index] = plus_value
        minus_di[index] = minus_value

    dx_seed = []
    for index in range(di_len, length):
        plus_value, minus_value = plus_di[index], minus_di[index]
        total = plus_value + minus_value if plus_value is not None else 0.0
        if total > 0:
            dx_seed.append(100.0 * (abs(plus_value - minus_value) / total))
            if len(dx_seed) == adx_smoothing:
                break
    if len(dx_seed) < adx_smoothing:
        return plus_di, minus_di, adx
    first_adx_index = di_len + adx_smoothing - 1
    adx_value = sum(dx_seed) / float(adx_smoothing)
    adx[first_adx_index] = adx_value
    for index in range(first_adx_index + 1, length):
        plus_value, minus_value = plus_di[index], minus_di[index]
        total = plus_value + minus_value if plus_value is not None else 0.0
        if not total > 0:
            continue
        dx = 100.0 * (abs(plus_value - minus_value) / total)
        adx_value = ((adx_value * (adx_smoothing - 1)) + dx) / float(adx_smoothing)
        adx[index] = adx_value
    return plus_di, minus_di, adx


def adx_replay_series(
    highs: Sequence[float | None], lows: Sequence[float | None], closes: Sequence[float | None],
    di_len: int, adx_smoothing: int, *, state: dict[str, Any],
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Exact ADX continuation where its original seed is causally provable.

    The legacy batch implementation backfills the nominal seed index if DX
    values are missing. That case cannot be continued causally: reject it
    explicitly rather than silently changing the strategy's numeric semantics.
    """
    if di_len <= 0 or adx_smoothing <= 0:
        raise ValueError("adx_replay_length_invalid")
    previous = state.get("previous")
    count = state.get("count", 0)
    seeds = state.get("seeds", [[], [], []])
    smooth = state.get("smooth")
    dx_seed = state.get("dx_seed", [])
    running = state.get("running")
    outputs = ([], [], [])
    for high, low, close in zip(highs, lows, closes):
        tr = plus = minus = 0.0
        if previous is not None and None not in (*previous, high, low):
            ph, pl, pc = previous
            up, down = float(high) - ph, pl - float(low)
            plus = up if up > down and up > 0 else 0.0
            minus = down if down > up and down > 0 else 0.0
            tr = max(float(high)-float(low), abs(float(high)-pc), abs(float(low)-pc))
        values = [None, None, None]
        if count:
            if smooth is None:
                for seed, value in zip(seeds, (tr, plus, minus)):
                    seed.append(value)
                if count == di_len:
                    smooth = [sum(seed) for seed in seeds]
                    seeds = [[], [], []]
            else:
                smooth = [old - old / float(di_len) + value for old, value in zip(smooth, (tr, plus, minus))]
            if smooth is not None:
                if smooth[0] > 0:
                    values[:2] = [100.0 * (smooth[1] / smooth[0]), 100.0 * (smooth[2] / smooth[0])]
                total = sum(values[:2]) if values[0] is not None else 0
                dx = 100.0 * (abs(values[0]-values[1]) / total) if total > 0 else None
                if running is None:
                    if dx is None:
                        raise ValueError("adx_replay_seed_unproven")
                    dx_seed.append(dx)
                    if len(dx_seed) == adx_smoothing:
                        running = sum(dx_seed) / float(adx_smoothing)
                        dx_seed = []
                        values[2] = running
                elif dx is not None:
                    running = ((running * (adx_smoothing-1)) + dx) / float(adx_smoothing)
                    values[2] = running
        for output, value in zip(outputs, values):
            output.append(value)
        previous = tuple(float(x) if x is not None else None for x in (high, low, close))
        count += 1
    state.update(previous=previous, count=count, seeds=seeds, smooth=smooth, dx_seed=dx_seed, running=running)
    return outputs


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
