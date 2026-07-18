"""Shared live strategy guardrail semantics."""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo


def evaluate_live_entry_guardrails(
    event: Mapping[str, Any],
    config: Mapping[str, Any],
    runtime_state: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate live entry guardrail blocking with runner-independent semantics."""

    if bool(runtime_state.get("manualLockoutActive")):
        return _blocked("manual_lockout")
    if bool(runtime_state.get("entrySuspended")):
        return _blocked("intent_pause")
    if bool(runtime_state.get("cooldownActive")):
        return _blocked("cooldown_active")
    if not bool(config.get("entryEnabled", True)):
        return _allowed("entry_disabled")
    if not _is_within_allowed_window(
        event,
        timezone_name=str(config.get("entryTimezone") or "America/New_York"),
        allowed_windows=_string_sequence(config.get("allowedWindows")),
        now_utc=runtime_state.get("nowUtc"),
    ):
        return _blocked("outside_allowed_window")
    if bool(config.get("dataQualityEnabled", True)) and bool(config.get("blockOnDataQualityRed", True)):
        dq = event.get("data_quality") or event.get("dataQuality")
        if isinstance(dq, Mapping):
            status = str(dq.get("status") or "").upper()
            if status == "RED":
                return _blocked("data_quality_red")

    vol = _coerce_float(event.get("vol_ticks"))
    if vol is None:
        vol = _coerce_float(event.get("volatility_scale"))
    min_entry_vol_ticks = max(0.0, _coerce_float(config.get("minEntryVolTicks"), 0.0) or 0.0)
    if vol is not None and vol < min_entry_vol_ticks:
        return _blocked("low_volatility", {"volTicks": vol, "minEntryVolTicks": min_entry_vol_ticks})

    max_spread_ticks = max(0.0, _coerce_float(config.get("maxSpreadTicks"), 0.0) or 0.0)
    if max_spread_ticks > 0.0:
        spread_ticks = resolve_spread_ticks(event, tick_size=_coerce_float(runtime_state.get("tickSize"), 1.0) or 1.0)
        if spread_ticks is not None and spread_ticks > max_spread_ticks:
            return _blocked("wide_spread", {"spreadTicks": spread_ticks, "maxSpreadTicks": max_spread_ticks})

    min_total_depth = max(0.0, _coerce_float(config.get("minTotalDepth"), 0.0) or 0.0)
    if min_total_depth > 0.0:
        total_depth = resolve_total_depth(event)
        if total_depth is not None and total_depth < min_total_depth:
            return _blocked("thin_depth", {"totalDepth": total_depth, "minTotalDepth": min_total_depth})

    return _allowed("live_entry_guardrails_passed")


def resolve_total_depth(event: Mapping[str, Any]) -> float | None:
    bid = _coerce_float(event.get("total_bid_size"))
    ask = _coerce_float(event.get("total_ask_size"))
    if bid is None and ask is None:
        return None
    return max(0.0, float(bid or 0.0) + float(ask or 0.0))


def resolve_spread_ticks(event: Mapping[str, Any], *, tick_size: float) -> float | None:
    spread = _coerce_float(event.get("spread"))
    if spread is None:
        best_bid = _coerce_float(event.get("best_bid"))
        best_ask = _coerce_float(event.get("best_ask"))
        if best_bid is not None and best_ask is not None:
            spread = max(0.0, best_ask - best_bid)
    if spread is None:
        return None
    tick = max(1e-9, float(tick_size or 1.0))
    if spread < 0:
        spread = abs(spread)
    if spread <= 0:
        return 0.0
    return float(spread) / tick


def next_allowed_window_start(
    event: Mapping[str, Any],
    *,
    timezone_name: str,
    allowed_windows: Sequence[str],
    now_utc: datetime,
) -> datetime | None:
    windows = _parse_allowed_windows(allowed_windows)
    if not windows:
        return None
    tz = _zoneinfo_or_utc(timezone_name)
    timestamp = _parse_timestamp(event.get("timestamp")) or now_utc
    local_now = timestamp.astimezone(tz)
    for offset_days in range(0, 8):
        candidate_date = (local_now + timedelta(days=offset_days)).date()
        for start, _ in windows:
            candidate_local = datetime.combine(candidate_date, start, tz)
            if candidate_local > local_now:
                return candidate_local.astimezone(timezone.utc)
    return None


def parse_allowed_windows(allowed_windows: Sequence[str]) -> tuple[tuple[dt_time, dt_time], ...]:
    return _parse_allowed_windows(allowed_windows)


def _is_within_allowed_window(
    event: Mapping[str, Any],
    *,
    timezone_name: str,
    allowed_windows: Sequence[str],
    now_utc: Any,
) -> bool:
    windows = _parse_allowed_windows(allowed_windows)
    if not windows:
        return True
    tz = _zoneinfo_or_utc(timezone_name)
    fallback_now = _parse_timestamp(now_utc) or datetime.now(timezone.utc)
    timestamp = _parse_timestamp(event.get("timestamp")) or fallback_now
    local_time = timestamp.astimezone(tz).time()
    for start, end in windows:
        if start <= end:
            if start <= local_time <= end:
                return True
        else:
            if local_time >= start or local_time <= end:
                return True
    return False


def _parse_allowed_windows(allowed_windows: Sequence[str]) -> tuple[tuple[dt_time, dt_time], ...]:
    windows: list[tuple[dt_time, dt_time]] = []
    for raw in allowed_windows:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text or "-" not in text:
            continue
        start_raw, end_raw = text.split("-", 1)
        try:
            start = _parse_hhmm(start_raw)
            end = _parse_hhmm(end_raw)
        except ValueError:
            continue
        windows.append((start, end))
    return tuple(windows)


def _parse_hhmm(value: str) -> dt_time:
    text = value.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid hh:mm value: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError(f"Invalid hh:mm value: {value!r}")
    return dt_time(hour=hour, minute=minute)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, (int, float)):
        try:
            timestamp = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            timestamp = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _zoneinfo_or_utc(timezone_name: str) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(timezone_name)
    except Exception:
        return timezone.utc


def _string_sequence(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return tuple(str(item) for item in value)
    return (str(value),)


def _coerce_float(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _blocked(reason: str, metrics: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {"decision": "block", "reason": reason, "metrics": dict(metrics or {})}


def _allowed(reason: str) -> dict[str, Any]:
    return {"decision": "allow", "reason": reason, "metrics": {}}
