"""One authoritative implementation for rolling and session-time statistics."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
import math
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo


def rolling_statistic(
    values: Sequence[float | None],
    *,
    window: int,
    minimum_periods: int,
    include_current: bool,
    statistic: Callable[[Sequence[float]], float],
) -> list[float | None]:
    result: list[float | None] = []
    for index in range(len(values)):
        end = index + 1 if include_current else index
        start = max(0, end - window)
        sample = [float(value) for value in values[start:end] if value is not None and math.isfinite(float(value))]
        result.append(float(statistic(sample)) if len(sample) >= minimum_periods else None)
    return result


def rolling_mean(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool) -> list[float | None]:
    return rolling_statistic(values, window=window, minimum_periods=minimum_periods, include_current=include_current, statistic=lambda sample: math.fsum(sample) / len(sample))


def rolling_stddev(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool) -> list[float | None]:
    def _std(sample: Sequence[float]) -> float:
        mean = math.fsum(sample) / len(sample)
        return math.sqrt(math.fsum((value - mean) ** 2 for value in sample) / len(sample))

    return rolling_statistic(values, window=window, minimum_periods=minimum_periods, include_current=include_current, statistic=_std)


def rolling_zscore(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool) -> list[float | None]:
    means = rolling_mean(values, window=window, minimum_periods=minimum_periods, include_current=include_current)
    deviations = rolling_stddev(values, window=window, minimum_periods=minimum_periods, include_current=include_current)
    return [
        None if value is None or mean is None or deviation in {None, 0.0} else (float(value) - mean) / deviation
        for value, mean, deviation in zip(values, means, deviations, strict=True)
    ]


def rolling_median(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool) -> list[float | None]:
    return rolling_statistic(values, window=window, minimum_periods=minimum_periods, include_current=include_current, statistic=lambda sample: float(median(sample)))


def quantile_linear(sample: Sequence[float], quantile: float) -> float:
    ordered = sorted(float(value) for value in sample)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def rolling_quantile(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool, quantile: float) -> list[float | None]:
    return rolling_statistic(values, window=window, minimum_periods=minimum_periods, include_current=include_current, statistic=lambda sample: quantile_linear(sample, quantile))


def rolling_percentile_rank(values: Sequence[float | None], *, window: int, minimum_periods: int, include_current: bool) -> list[float | None]:
    result: list[float | None] = []
    for index, current in enumerate(values):
        end = index + 1 if include_current else index
        sample = [float(value) for value in values[max(0, end - window):end] if value is not None and math.isfinite(float(value))]
        if current is None or len(sample) < minimum_periods:
            result.append(None)
            continue
        below = sum(value < float(current) for value in sample)
        equal = sum(value == float(current) for value in sample)
        result.append((below + 0.5 * equal) / len(sample))
    return result


def session_time_quantile(
    values: Sequence[float | None],
    rows: Sequence[Mapping[str, Any]],
    *,
    sessions: int,
    minimum_periods: int,
    include_current: bool,
    quantile: float,
    session_timezone: str,
    bucket_minutes: int,
) -> list[float | None]:
    timezone = ZoneInfo(session_timezone)
    history: dict[int, list[tuple[str, float]]] = defaultdict(list)
    result: list[float | None] = []
    for index, (value, row) in enumerate(zip(values, rows, strict=True)):
        timestamp = _parse_timestamp(row.get("eventTime") or row.get("end") or row.get("timestamp"), index=index)
        local = timestamp.astimezone(timezone)
        bucket = (local.hour * 60 + local.minute) // bucket_minutes
        session = local.date().isoformat()
        if include_current and value is not None:
            _upsert_session(history[bucket], session, float(value))
        sample = [item[1] for item in history[bucket][-sessions:]]
        result.append(quantile_linear(sample, quantile) if len(sample) >= minimum_periods else None)
        if not include_current and value is not None:
            _upsert_session(history[bucket], session, float(value))
    return result


def validate_rolling_window(parameters: Mapping[str, Any]) -> tuple[int, int, bool]:
    window_config = parameters.get("window")
    if not isinstance(window_config, Mapping) or window_config.get("type") != "rolling_bars":
        raise ValueError("window must be {type: rolling_bars, bars: <positive integer>}.")
    bars = window_config.get("bars")
    minimum = parameters.get("minimumPeriods")
    include = parameters.get("includeCurrent")
    if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
        raise ValueError("window.bars must be a positive integer.")
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1 or minimum > bars:
        raise ValueError("minimumPeriods must be between 1 and window.bars.")
    if not isinstance(include, bool):
        raise ValueError("includeCurrent must be boolean.")
    return bars, minimum, include


def validate_session_window(parameters: Mapping[str, Any]) -> tuple[int, int, bool, float, str, int]:
    window_config = parameters.get("window")
    if not isinstance(window_config, Mapping) or window_config.get("type") != "session_time":
        raise ValueError("window.type must be session_time.")
    sessions = window_config.get("sessions")
    timezone = str(window_config.get("sessionTimezone") or "").strip()
    bucket_minutes = window_config.get("bucketMinutes")
    minimum = parameters.get("minimumPeriods")
    include = parameters.get("includeCurrent")
    quantile = parameters.get("quantile")
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 1:
        raise ValueError("window.sessions must be a positive integer.")
    if isinstance(bucket_minutes, bool) or not isinstance(bucket_minutes, int) or bucket_minutes < 1 or 1440 % bucket_minutes:
        raise ValueError("window.bucketMinutes must be a positive divisor of 1440.")
    try:
        ZoneInfo(timezone)
    except (KeyError, ValueError) as exc:
        raise ValueError("window.sessionTimezone must be a valid IANA timezone.") from exc
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1 or minimum > sessions:
        raise ValueError("minimumPeriods must be between 1 and window.sessions.")
    if not isinstance(include, bool):
        raise ValueError("includeCurrent must be boolean.")
    if isinstance(quantile, bool) or not isinstance(quantile, (int, float)) or not 0.0 <= float(quantile) <= 1.0:
        raise ValueError("quantile must be between 0 and 1.")
    if parameters.get("interpolation") != "linear":
        raise ValueError("interpolation must be linear.")
    return sessions, minimum, include, float(quantile), timezone, bucket_minutes


def _upsert_session(items: list[tuple[str, float]], session: str, value: float) -> None:
    if items and items[-1][0] == session:
        items[-1] = (session, value)
    else:
        items.append((session, value))


def _parse_timestamp(value: Any, *, index: int) -> datetime:
    token = str(value or "").strip()
    if token.endswith("Z"):
        token = token[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError as exc:
        raise ValueError(f"rows[{index}] has an invalid timestamp.") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"rows[{index}] timestamp must include a timezone.")
    return parsed


__all__ = [
    "quantile_linear", "rolling_mean", "rolling_median", "rolling_percentile_rank",
    "rolling_quantile", "rolling_statistic", "rolling_stddev", "rolling_zscore",
    "session_time_quantile", "validate_rolling_window", "validate_session_window",
]
