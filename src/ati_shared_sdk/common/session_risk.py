"""Calendar-backed session safety shared by research and live Risk adapters.

The caller owns calendar selection (including RTH/ETH), provenance and refresh.
We never guess recurring market hours: timezone-aware exchange windows already
encode daylight saving, holidays, early closes and overnight trading sessions.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping, Sequence

from .workflow_timeframes import workflow_timeframe_seconds
from .market_data.session_grid import canonical_matching_intervals


NO_OVERNIGHT_DEFAULT_PARAMS = {
    "noEntryBeforeCloseMinutes": 5,
    "forceCloseBeforeCloseMinutes": 1,
}


class SessionPolicyError(ValueError):
    """An observable fail-closed session/calendar or historical-fill failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def session_utc(value: Any) -> datetime:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("naive timestamp")
        return parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SessionPolicyError(
            "SESSION_TIMESTAMP_INVALID", "session policy requires valid timezone-aware timestamps"
        ) from exc


def _minutes(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SessionPolicyError("SESSION_PARAMS_INVALID", f"{name} must be finite and nonnegative") from exc
    if isinstance(value, bool) or not math.isfinite(result) or result < 0:
        raise SessionPolicyError("SESSION_PARAMS_INVALID", f"{name} must be finite and nonnegative")
    return result


def session_cutoff(closed: datetime, minutes: float) -> datetime:
    try:
        return closed - timedelta(minutes=minutes)
    except OverflowError as exc:
        raise SessionPolicyError("SESSION_PARAMS_INVALID", "session cutoff offset is outside the supported timestamp range") from exc


def normalize_no_overnight_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    if params is not None and not isinstance(params, Mapping):
        raise SessionPolicyError("SESSION_PARAMS_INVALID", "no_overnight_positions params must be an object")
    values = dict(params or {})
    unknown = set(values) - set(NO_OVERNIGHT_DEFAULT_PARAMS) - {'fixedSession'}
    if unknown:
        raise SessionPolicyError("SESSION_PARAMS_INVALID", f"unsupported no_overnight_positions params: {', '.join(sorted(unknown))}")
    normalized = {name: _minutes(values.get(name, default), name) for name, default in NO_OVERNIGHT_DEFAULT_PARAMS.items()}
    if normalized["noEntryBeforeCloseMinutes"] < normalized["forceCloseBeforeCloseMinutes"]:
        raise SessionPolicyError("SESSION_PARAMS_INVALID", "noEntryBeforeCloseMinutes must be >= forceCloseBeforeCloseMinutes")
    if 'fixedSession' in values:
        from .fixed_session import normalize_fixed_session
        try:
            normalized['fixedSession'] = normalize_fixed_session(values['fixedSession'])
        except ValueError as exc:
            raise SessionPolicyError('SESSION_PARAMS_INVALID', str(exc)) from exc
    return normalized


@dataclass(frozen=True)
class ExchangeSession:
    opened: datetime
    closed: datetime
    label: datetime
    matching_intervals: tuple[tuple[datetime, datetime], ...] = ()

    def is_matching(self, moment: datetime) -> bool:
        # Availability is not identity: a scheduled pause remains the same
        # session for exposure, daily equity, and liquidation deadlines.
        return any(left <= moment < right for left, right in (
            self.matching_intervals or ((self.opened, self.closed),)
        ))


class SessionCalendar:
    """Validated snapshot; adapters may cache it until their calendar changes."""

    def __init__(self, rows: Any, *, symbol: str | None = None) -> None:
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)) or not rows:
            raise SessionPolicyError("SESSION_CALENDAR_MISSING", "frozen execution session calendar is missing")
        sessions: list[ExchangeSession] = []
        normalized_symbol = str(symbol or "").strip().upper()
        for row in rows:
            if not isinstance(row, Mapping):
                raise SessionPolicyError("SESSION_CALENDAR_INVALID", "exchange session rows must be objects")
            row_symbol = str(row.get("symbol") or "").strip().upper()
            if row_symbol:
                if not normalized_symbol:
                    raise SessionPolicyError("SESSION_SYMBOL_REQUIRED", "symbol is required for symbol-specific exchange sessions")
                if row_symbol != normalized_symbol:
                    continue
            try:
                opened, closed = session_utc(row["sessionOpen"]), session_utc(row["sessionClose"])
                label = session_utc(row.get("startTime", row["sessionOpen"]))
            except (KeyError, SessionPolicyError) as exc:
                raise SessionPolicyError("SESSION_CALENDAR_INVALID", "invalid timezone-aware exchange session window") from exc
            if opened >= closed:
                raise SessionPolicyError("SESSION_CALENDAR_INVALID", "exchange session open must precede close")
            try:
                intervals = canonical_matching_intervals(row)
            except ValueError as exc:
                raise SessionPolicyError("SESSION_CALENDAR_INVALID", str(exc)) from exc
            sessions.append(ExchangeSession(opened, closed, label,
                intervals if len(intervals) > 1 else ()))
        sessions.sort(key=lambda row: row.opened)
        if not sessions:
            raise SessionPolicyError("SESSION_CALENDAR_MISSING", "exchange session calendar has no rows for the symbol")
        if any(left.closed > right.opened for left, right in zip(sessions, sessions[1:])):
            raise SessionPolicyError("SESSION_CALENDAR_INVALID", "exchange sessions overlap")
        if len({row.label for row in sessions}) != len(sessions):
            raise SessionPolicyError("SESSION_CALENDAR_INVALID", "exchange session labels must be unique")
        self.sessions = tuple(sessions)
        self.opens = tuple(row.opened for row in sessions)
        self.labels = {row.label: row for row in sessions}

    def at(self, timestamp: Any, timeframe: str = "1m", *, include_close: bool = False) -> ExchangeSession | None:
        moment = session_utc(timestamp)
        if timeframe == "1d" and moment in self.labels:
            return self.labels[moment]
        index = bisect_right(self.opens, moment) - 1
        if index < 0:
            return None
        session = self.sessions[index]
        if moment < session.closed or (include_close and moment == session.closed):
            return session
        return None


def session_calendar(rows: Any, *, symbol: str | None = None) -> SessionCalendar:
    from .fixed_session import FixedSessionClock
    if isinstance(rows, FixedSessionClock):
        return rows
    return rows if isinstance(rows, SessionCalendar) else SessionCalendar(rows, symbol=symbol)


def session_entry_time(
    session_windows: Any,
    timestamp: Any,
    timeframe: str,
    *,
    at_close: bool = False,
    no_entry_before_close_minutes: float = 0,
    force_close_before_close_minutes: float = 0,
    symbol: str | None = None,
) -> datetime | None:
    calendar = session_calendar(session_windows, symbol=symbol)
    moment = session_utc(timestamp)
    session = calendar.at(moment, timeframe)
    if session is None:
        return None
    if timeframe == "1d" and moment == session.label:
        moment = session.closed if at_close else session.opened
    elif not session.is_matching(moment):
        return None
    elif at_close:
        seconds = workflow_timeframe_seconds(timeframe)
        if seconds is None or seconds <= 0:
            raise SessionPolicyError("SESSION_TIMEFRAME_INVALID", "unsupported timeframe for frozen entry policy")
        end = moment + timedelta(seconds=seconds)
        if session.matching_intervals and not any(
                left <= moment < end <= right for left, right in session.matching_intervals):
            return None
        moment = end
    offset = max(_minutes(no_entry_before_close_minutes, "noEntryBeforeCloseMinutes"), _minutes(force_close_before_close_minutes, "forceCloseBeforeCloseMinutes"))
    cutoff = session_cutoff(session.closed, offset)
    return moment if session.opened <= moment < cutoff and session.is_matching(moment) else None


def historical_session_liquidation(
    session_windows: Any,
    bar: Mapping[str, Any],
    timeframe: str,
    position_entry: Any,
    *,
    force_close_before_close_minutes: float = 0,
    symbol: str | None = None,
    deadline_bar_open: bool = False,
    require_deadline_close: bool = False,
) -> dict[str, Any] | None:
    """Return only a price observable by the position's own session deadline.

    Close is available exactly at the cutoff. The default uses the open of a
    straddling bar. An explicit close policy requires a bar ending at the cutoff.
    A later session or missing causal price is an error.
    """
    calendar = session_calendar(session_windows, symbol=symbol)
    entered = session_utc(position_entry)
    session = calendar.at(entered, timeframe)
    if session is None:
        raise SessionPolicyError("POSITION_SESSION_MISSING", "position entry has no frozen exchange session")
    if timeframe == "1d" and entered == session.label:
        entered = session.opened
    start = session_utc(bar.get("timestamp") or bar.get("time"))
    seconds = workflow_timeframe_seconds(timeframe)
    if seconds is None or seconds <= 0:
        raise SessionPolicyError("SESSION_TIMEFRAME_INVALID", "unsupported timeframe for frozen liquidation policy")
    end = session_utc(bar["end"]) if bar.get("end") is not None else start + timedelta(seconds=seconds)
    if timeframe == "1d" and start == session.label:
        start, end = session.opened, session.closed
    if end <= start:
        raise SessionPolicyError("SESSION_BAR_INVALID", "liquidation bar end must follow its start")
    if timeframe != "1d" and session.matching_intervals and session.opened <= start < session.closed:
        if not any(left <= start < min(end, session.closed) <= right
                   for left, right in session.matching_intervals):
            raise SessionPolicyError("SESSION_BAR_INVALID", "liquidation bar occupies or crosses a session matching pause")
    offset = _minutes(force_close_before_close_minutes, "forceCloseBeforeCloseMinutes")
    cutoff = session_cutoff(session.closed, offset)
    if cutoff < session.opened:
        raise SessionPolicyError("SESSION_CUTOFF_INVALID", "force-close cutoff precedes this exchange session")
    if end < cutoff or (deadline_bar_open and start < cutoff):
        return None
    if (start >= session.closed and not (deadline_bar_open and start == cutoff)) or start > cutoff:
        raise SessionPolicyError("SESSION_LIQUIDATION_MISSED", "no bar was available to liquidate before the frozen session close cutoff")
    if require_deadline_close and end != cutoff:
        raise SessionPolicyError("SESSION_LIQUIDATION_MISSED", "no bar closed at the frozen session cutoff")
    fill_at = cutoff if end == cutoff and not deadline_bar_open else start
    if fill_at < entered or fill_at < session.opened:
        raise SessionPolicyError("SESSION_LIQUIDATION_PRICE_UNAVAILABLE", "no causal liquidation price is available after position entry and before session cutoff")
    try:
        raw_price = bar["close"] if end == cutoff and not deadline_bar_open else bar["open"]
        if isinstance(raw_price, bool):
            raise ValueError("boolean price")
        price = float(raw_price)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise SessionPolicyError("SESSION_LIQUIDATION_PRICE_UNAVAILABLE", "session liquidation requires an observable valid price") from exc
    if not math.isfinite(price) or price <= 0:
        raise SessionPolicyError("SESSION_LIQUIDATION_PRICE_UNAVAILABLE", "session liquidation requires a finite positive price")
    return {
        "timestamp": fill_at,
        "price": price,
        "sessionOpen": session.opened,
        "sessionClose": session.closed,
        "forceCloseCutoff": cutoff,
        "priceSource": "close" if end == cutoff and not deadline_bar_open else "open",
    }


def no_overnight_rule_params(risk_spec: Any) -> dict[str, Any] | None:
    """Aggregate enabled Strategy Risk rows without weakening another rule.

    Accepts V2/runtime grouped rules, V3 overlay rows or their Pydantic model.
    Absence or an explicitly disabled enclosing Risk spec is a no-op. Account
    and research hard limits must be evaluated separately and intersected by
    callers; this strategy preference never switches those constraints off.
    """
    if risk_spec is None:
        return None
    if not isinstance(risk_spec, Mapping):
        dump = getattr(risk_spec, "model_dump", None)
        if not callable(dump):
            return None
        risk_spec = dump(by_alias=True)
    if risk_spec.get("enabled") is False:
        return None
    rules = risk_spec.get("rules")
    if isinstance(rules, Mapping):
        rows = [row for group in rules.values() if isinstance(group, list) for row in group]
    elif isinstance(rules, list):
        rows = rules
    else:
        return None
    effective: dict[str, Any] | None = None
    for row in rows:
        if not isinstance(row, Mapping) or row.get("enabled") is False:
            continue
        if (row.get("type") or row.get("ruleType")) != "no_overnight_positions":
            continue
        values = normalize_no_overnight_params(row.get("params"))
        if effective is None:
            effective = values
        else:
            if effective.get('fixedSession') != values.get('fixedSession'):
                raise SessionPolicyError('SESSION_PARAMS_CONFLICT', 'No-overnight rules use different session modes or clocks')
            effective = {**effective, **{name: max(effective[name], values[name]) for name in NO_OVERNIGHT_DEFAULT_PARAMS}}
    return effective

