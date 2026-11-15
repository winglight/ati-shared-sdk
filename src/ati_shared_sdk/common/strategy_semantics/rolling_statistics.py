"""One authoritative implementation for rolling and session-time statistics."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
import math
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np


def _finite_builtin_values(values: Sequence[float | None]) -> list[float | None] | None:
    """Normalize only inert builtins; unusual inputs retain the scalar semantics."""
    if type(values) not in (list, tuple):
        return None
    normalized: list[float | None] = []
    for value in values:
        if value is None:
            normalized.append(None)
            continue
        if type(value) not in (int, float, bool):
            return None
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        normalized.append(number)
    return normalized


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

    if (type(window) is int and window >= 1 and type(minimum_periods) is int
            and 1 <= minimum_periods <= window and type(include_current) is bool):
        normalized = _finite_builtin_values(values)
        if normalized is not None:
            # Keep the exact fsum/squared-deviation calculation, including its
            # operation order. Only repeated conversion/filtering is removed.
            complete = None not in normalized
            missing = 0
            result: list[float | None] = []
            for index in range(len(normalized)):
                end = index + 1 if include_current else index
                if not complete:
                    if end:
                        missing += normalized[end - 1] is None
                    if end > window:
                        missing -= normalized[end - window - 1] is None
                if min(end, window) - missing < minimum_periods:
                    result.append(None)
                    continue
                sample = normalized[max(0, end - window):end]
                if missing:
                    sample = [value for value in sample if value is not None]
                result.append(float(_std(sample)))
            return result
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
    state: dict[str, Any] | None = None,
) -> list[float | None]:
    if state is not None:
        return _session_time_quantile_scalar(values, rows, sessions=sessions, minimum_periods=minimum_periods,
            include_current=include_current, quantile=quantile, session_timezone=session_timezone,
            bucket_minutes=bucket_minutes, state=state)
    fast_result = _try_session_time_quantile(
        values, rows, sessions=sessions, minimum_periods=minimum_periods,
        include_current=include_current, quantile=quantile,
        session_timezone=session_timezone, bucket_minutes=bucket_minutes,
    )
    if fast_result is not None:
        return fast_result
    return _session_time_quantile_scalar(
        values, rows, sessions=sessions, minimum_periods=minimum_periods,
        include_current=include_current, quantile=quantile,
        session_timezone=session_timezone, bucket_minutes=bucket_minutes,
    )


def _session_time_quantile_scalar(
    values: Sequence[float | None],
    rows: Sequence[Mapping[str, Any]],
    *,
    sessions: int,
    minimum_periods: int,
    include_current: bool,
    quantile: float,
    session_timezone: str,
    bucket_minutes: int,
    state: dict[str, Any] | None = None,
) -> list[float | None]:
    timezone = ZoneInfo(session_timezone)
    history: dict[int, list[tuple[str, float]]] = defaultdict(list)
    observed_history = defaultdict(list)
    identity = dict(sessions=sessions, minimum_periods=minimum_periods, include_current=include_current,
                    quantile=quantile, session_timezone=session_timezone, bucket_minutes=bucket_minutes)
    last_time = None
    if state:
        if (set(state) != {"schema", "identity", "buckets", "lastTimestamp"}
                or state.get("schema") != "session_quantile.v1" or state.get("identity") != identity
                or not isinstance(state.get("buckets"), dict)):
            raise ValueError("session_quantile_replay_identity_changed")
        last_time = _parse_timestamp(state["lastTimestamp"], index=0)
        for key, entries in state["buckets"].items():
            if (not isinstance(key, str) or not key.isdigit() or str(int(key)) != key
                    or not 0 <= int(key) <= 1439 // bucket_minutes or not isinstance(entries, list)
                    or len(entries) > sessions):
                raise ValueError("session_quantile_replay_state_invalid")
            for entry in entries:
                if not isinstance(entry, list) or len(entry) != 3:
                    raise ValueError("session_quantile_replay_state_invalid")
                day, value, stamp = entry
                if (not isinstance(day, str) or datetime.fromisoformat(day).date().isoformat() != day
                        or type(value) not in (int, float)
                        or (history[int(key)] and history[int(key)][-1][0] == day)):
                    raise ValueError("session_quantile_replay_state_invalid")
                observed = _parse_timestamp(stamp, index=0)
                observed_local = observed.astimezone(timezone)
                if (observed > last_time
                        or (observed_history[int(key)] and observed <= observed_history[int(key)][-1])
                        or observed_local.date().isoformat() != day
                        or (observed_local.hour * 60 + observed_local.minute) // bucket_minutes != int(key)
                        or not math.isfinite(value)):
                    raise ValueError("session_quantile_replay_state_invalid")
                history[int(key)].append((day, value)); observed_history[int(key)].append(observed)
    result: list[float | None] = []
    for index, (value, row) in enumerate(zip(values, rows, strict=True)):
        timestamp = _parse_timestamp(row.get("eventTime") or row.get("end") or row.get("timestamp"), index=index)
        if state is not None and last_time is not None and timestamp <= last_time:
            raise ValueError("session_quantile_replay_source_order_invalid")
        last_time = timestamp
        local = timestamp.astimezone(timezone)
        bucket = (local.hour * 60 + local.minute) // bucket_minutes
        session = local.date().isoformat()
        if include_current and value is not None:
            if state is not None:
                if history[bucket] and history[bucket][-1][0] == session:
                    observed_history[bucket][-1] = timestamp
                else:
                    observed_history[bucket].append(timestamp)
            _upsert_session(history[bucket], session, float(value))
        sample = [item[1] for item in history[bucket][-sessions:]]
        result.append(quantile_linear(sample, quantile) if len(sample) >= minimum_periods else None)
        if not include_current and value is not None:
            if state is not None:
                if history[bucket] and history[bucket][-1][0] == session:
                    observed_history[bucket][-1] = timestamp
                else:
                    observed_history[bucket].append(timestamp)
            _upsert_session(history[bucket], session, float(value))
        if state is not None:
            # Original upsert only replaces the last entry when its date is
            # equal; nonconsecutive repeated dates are distinct observations.
            # Thus only the exact last-N entries can affect any future sample.
            history[bucket] = history[bucket][-sessions:]
            observed_history[bucket] = observed_history[bucket][-sessions:]
    if state is not None and len(rows) > 0:
        replacement = dict(schema="session_quantile.v1", identity=identity, lastTimestamp=last_time.isoformat(),
            buckets={str(key): [[day, val, stamp.isoformat()] for (day, val), stamp in zip(items, observed_history[key], strict=True)]
                     for key, items in history.items()})
        state.clear(); state.update(replacement)
    return result


def _try_session_time_quantile(
    values: Sequence[float | None],
    rows: Sequence[Mapping[str, Any]],
    *,
    sessions: int,
    minimum_periods: int,
    include_current: bool,
    quantile: float,
    session_timezone: str,
    bucket_minutes: int,
) -> list[float | None] | None:
    # Do not change direct callers' coercion, exception, mutation or duplicate
    # upsert behavior. These guards precede all timestamp parsing / computation.
    if not (type(sessions) is int and sessions >= 1
            and type(minimum_periods) is int and 1 <= minimum_periods <= sessions
            and type(include_current) is bool and type(quantile) in (int, float)
            and 0.0 <= quantile <= 1.0 and type(session_timezone) is str
            and type(bucket_minutes) is int and bucket_minutes >= 1
            and 1440 % bucket_minutes == 0
            and type(rows) in (list, tuple) and type(values) in (list, tuple)
            and len(values) == len(rows)):
        return None
    normalized = _finite_builtin_values(values)
    if normalized is None:
        return None
    # Python's stable ordering of differently signed zeros must be preserved.
    # Keep this uncommon case on the authoritative scalar path.
    if any(value == 0.0 and math.copysign(1.0, value) < 0.0
           for value in normalized if value is not None):
        return None
    timezone = ZoneInfo(session_timezone)
    groups: dict[int, list[int]] = defaultdict(list)
    seen: set[tuple[str, int]] = set()
    for index, row in enumerate(rows):
        if type(row) is not dict or any(type(key) is not str for key in row):
            return None
        token = None
        for field in ("eventTime", "end", "timestamp"):
            token = row.get(field)
            if token is not None and type(token) is not str:
                return None
            if token:
                break
        timestamp = _parse_timestamp(token, index=index)
        local = timestamp.astimezone(timezone)
        bucket = (local.hour * 60 + local.minute) // bucket_minutes
        key = (local.date().isoformat(), bucket)
        if key in seen:
            return None
        seen.add(key)
        groups[bucket].append(index)

    result: list[float | None] = [None] * len(values)
    for indices in groups.values():
        sample_values: list[float] = []
        ends: list[int] = []
        for index in indices:
            value = normalized[index]
            if include_current and value is not None:
                sample_values.append(value)
            ends.append(len(sample_values))
            if not include_current and value is not None:
                sample_values.append(value)
        if len(sample_values) < minimum_periods:
            continue

        width = min(sessions, len(sample_values))
        padded = np.empty(len(sample_values) + width - 1, dtype=np.float64)
        padded[:width - 1] = np.nan
        padded[width - 1:] = sample_values
        windows = np.lib.stride_tricks.sliding_window_view(padded, width)
        # Warmup windows have no output and need no sorting/interpolation.
        quantiles: list[float | None] = [None] * (minimum_periods - 1)
        # Bound sorting scratch space independently of session/bucket sizes.
        batch_size = max(1, 262144 // width)
        with np.errstate(all="ignore"):
            for start in range(minimum_periods - 1, len(sample_values), batch_size):
                stop = min(start + batch_size, len(sample_values))
                ordered = np.sort(windows[start:stop], axis=1, kind="stable")
                counts = np.minimum(np.arange(start + 1, stop + 1), width)
                positions = (counts - 1) * float(quantile)
                lower = np.floor(positions).astype(np.intp)
                upper = np.ceil(positions).astype(np.intp)
                weights = positions - lower
                row_indices = np.arange(stop - start)
                lows = ordered[row_indices, lower]
                highs = ordered[row_indices, upper]
                # Deliberately match quantile_linear's separate multiply/add,
                # rather than np.quantile's different interpolation formula.
                interpolated = lows * (1.0 - weights) + highs * weights
                quantiles.extend(np.where(lower == upper, lows, interpolated).tolist())
        for index, end in zip(indices, ends, strict=True):
            if end >= minimum_periods:
                result[index] = quantiles[end - 1]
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
