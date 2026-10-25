"""Causal same-time-of-day intraday noise-area boundaries."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time
import math
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.history_requirements import HistoryRequirement, SessionTimeHistoryWindow

from .base import (
    IndicatorDefinition,
    InputPortDefinition,
    OutputPortDefinition,
    ParameterDefinition,
)
from .factory import CallableIndicatorKernel, numeric_series


INTRADAY_NOISE_HISTORY_VERSION = "intraday-noise-session-history.v2"


DEFINITION = IndicatorDefinition(
    name="intraday_noise_area",
    version="1.0.0",
    title="Intraday Noise Area",
    title_zh="日内噪声区间",
    description=(
        "Gap-aware upper and lower boundaries based on the mean absolute move "
        "from the session open in prior sessions at the same local-time bucket."
    ),
    description_zh="按本地同一时刻统计历史会话相对开盘绝对波动，并计算缺口感知上下边界。",
    category="trend",
    aliases=("noise_area", "same_time_intraday_noise_band"),
    input_ports=(
        InputPortDefinition("open", default_ref="bar.open"),
        InputPortDefinition("close", default_ref="bar.close"),
        InputPortDefinition(
            "timestamp",
            data_type="series<string>",
            default_ref="bar.timestamp",
        ),
    ),
    parameters=(
        ParameterDefinition("sessions", "integer", 14, minimum=1),
        ParameterDefinition("minimumPeriods", "integer", 14, minimum=1),
        ParameterDefinition("volatilityMultiplier", "number", 1.0, exclusive_minimum=0),
        ParameterDefinition(
            "sessionTimezone", "string", "America/New_York", control="timezone"
        ),
        ParameterDefinition("sessionOpenTime", "string", "09:30"),
        ParameterDefinition("sessionCloseTime", "string", "16:00"),
        ParameterDefinition("bucketMinutes", "integer", 5, minimum=1),
    ),
    output_ports=(
        OutputPortDefinition("upper", default_alias="noiseUpper"),
        OutputPortDefinition("lower", default_alias="noiseLower"),
        OutputPortDefinition("averageMove", default_alias="noiseAverageMove"),
        OutputPortDefinition("sessionOpen", default_alias="noiseSessionOpen"),
        OutputPortDefinition("previousClose", default_alias="noisePreviousClose"),
    ),
)


def _timestamp(value: Any, index: int) -> datetime:
    token = str(value or "").strip()
    if token.endswith("Z"):
        token = token[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError as exc:
        raise ValueError(f"timestamp[{index}] is invalid") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp[{index}] must include a timezone")
    return parsed


def _validate(_inputs: Mapping[str, Any], parameters: Mapping[str, Any]) -> None:
    sessions = parameters["sessions"]
    minimum = parameters["minimumPeriods"]
    bucket_minutes = parameters["bucketMinutes"]
    multiplier = parameters["volatilityMultiplier"]
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 1:
        raise ValueError("sessions must be a positive integer")
    if (
        isinstance(minimum, bool)
        or not isinstance(minimum, int)
        or minimum < 1
        or minimum > sessions
    ):
        raise ValueError("minimumPeriods must be between 1 and sessions")
    if (
        isinstance(bucket_minutes, bool)
        or not isinstance(bucket_minutes, int)
        or bucket_minutes < 1
        or 1440 % bucket_minutes
    ):
        raise ValueError("bucketMinutes must be a positive divisor of 1440")
    if (
        isinstance(multiplier, bool)
        or not isinstance(multiplier, (int, float))
        or not math.isfinite(float(multiplier))
        or float(multiplier) <= 0
    ):
        raise ValueError("volatilityMultiplier must be positive")
    try:
        ZoneInfo(str(parameters["sessionTimezone"]))
    except (KeyError, ValueError) as exc:
        raise ValueError("sessionTimezone must be a valid IANA timezone") from exc
    session_open = _session_time(parameters["sessionOpenTime"], "sessionOpenTime")
    session_close = _session_time(parameters["sessionCloseTime"], "sessionCloseTime")
    if session_open >= session_close:
        raise ValueError("sessionOpenTime must be earlier than sessionCloseTime")


def _session_time(value: Any, name: str) -> time:
    try:
        parsed = time.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO local time") from exc
    if parsed.tzinfo is not None:
        raise ValueError(f"{name} must not include a timezone")
    return parsed


def _required_history(parameters: Mapping[str, Any]) -> HistoryRequirement:
    # Comparable exchange-local sessions cannot be estimated from a number of
    # bars: ETH data, weekends and DST make that estimate non-causal at a new
    # replay boundary. Use the shared calendar acquisition/readiness contract;
    # the kernel still owns RTH filtering and the unchanged boundary formula.
    return HistoryRequirement(
        calendar_windows=(
            SessionTimeHistoryWindow(
                sessions=int(parameters["sessions"]),
                session_timezone=str(parameters["sessionTimezone"]),
                bucket_minutes=int(parameters["bucketMinutes"]),
                include_current=False,
                active_session_open=str(parameters["sessionOpenTime"]),
                active_session_close=str(parameters["sessionCloseTime"]),
                minimum_comparable_sessions=int(parameters["minimumPeriods"]),
            ),
        ),
    )


def _upsert(items: list[tuple[str, float]], session: str, value: float) -> None:
    if items and items[-1][0] == session:
        items[-1] = (session, value)
    else:
        items.append((session, value))


def _compute(context, inputs, parameters):
    opens = numeric_series(inputs["open"])
    closes = numeric_series(inputs["close"])
    timestamps: Sequence[Any] = inputs["timestamp"]  # type: ignore[assignment]
    if not (len(opens) == len(closes) == len(timestamps)):
        raise ValueError("open, close, and timestamp inputs must have equal lengths")

    timezone = ZoneInfo(str(parameters["sessionTimezone"]))
    sessions = int(parameters["sessions"])
    minimum = int(parameters["minimumPeriods"])
    bucket_minutes = int(parameters["bucketMinutes"])
    multiplier = float(parameters["volatilityMultiplier"])
    session_open_time = _session_time(parameters["sessionOpenTime"], "sessionOpenTime")
    session_close_time = _session_time(parameters["sessionCloseTime"], "sessionCloseTime")
    # The batch and continuation paths execute the same loop. Retain the exact
    # per-bucket suffix, including the current session's upsert semantics.
    saved_state = getattr(context, "replay_state", None)
    state = saved_state if saved_state is not None else {}
    identity = dict(parameters)
    if state.setdefault("parameters", identity) != identity:
        raise ValueError("intraday_noise_checkpoint_parameters_changed")
    history = defaultdict(list, {int(key): list(values) for key, values in state.get("history", {}).items()})
    current_session = state.get("currentSession")
    current_open = state.get("currentOpen")
    previous_close = state.get("previousClose")
    last_rth_close = state.get("lastRthClose")
    upper: list[float | None] = []
    lower: list[float | None] = []
    average_move: list[float | None] = []
    session_open: list[float | None] = []
    prior_close: list[float | None] = []

    for index, (open_value, close_value, raw_timestamp) in enumerate(
        zip(opens, closes, timestamps, strict=True)
    ):
        local = _timestamp(raw_timestamp, index).astimezone(timezone)
        session = local.date().isoformat()
        bucket = (local.hour * 60 + local.minute) // bucket_minutes
        if session != current_session:
            previous_close = last_rth_close
            current_open = None
            current_session = session
        local_time = local.time().replace(tzinfo=None)
        if not session_open_time <= local_time <= session_close_time:
            upper.append(None)
            lower.append(None)
            average_move.append(None)
            session_open.append(None)
            prior_close.append(previous_close)
            continue
        if current_open is None and open_value is not None:
            current_open = open_value

        sample = [value for _, value in history[bucket][-sessions:]]
        mean_move = math.fsum(sample) / len(sample) if len(sample) >= minimum else None
        anchor_open = current_open
        anchor_previous = previous_close if previous_close is not None else anchor_open
        if mean_move is None or anchor_open is None or anchor_previous is None:
            upper.append(None)
            lower.append(None)
        else:
            width = multiplier * mean_move
            upper.append(max(anchor_open, anchor_previous) * (1.0 + width))
            lower.append(min(anchor_open, anchor_previous) * (1.0 - width))
        average_move.append(mean_move)
        session_open.append(anchor_open)
        prior_close.append(previous_close)

        if close_value is not None and anchor_open not in {None, 0.0}:
            _upsert(history[bucket], session, abs(close_value / anchor_open - 1.0))
            history[bucket] = history[bucket][-sessions:]
            last_rth_close = close_value

    state.update(history={str(key): values for key, values in history.items()},
                 currentSession=current_session, currentOpen=current_open,
                 previousClose=previous_close, lastRthClose=last_rth_close)
    return {
        "upper": upper,
        "lower": lower,
        "averageMove": average_move,
        "sessionOpen": session_open,
        "previousClose": prior_close,
    }


KERNEL = CallableIndicatorKernel(
    DEFINITION,
    _compute,
    validate=_validate,
    required_history=_required_history,
)
