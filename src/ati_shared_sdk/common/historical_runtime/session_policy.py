"""Historical adapters for the SDK's calendar-backed session safety.

Research hard limits retain their frozen RTH calendar and zero-minute close.
The optional Strategy Risk rule uses separately selected session evidence.
"""
from datetime import datetime, timedelta
from typing import Any, Mapping

from ati_shared_sdk.common.strategy_execution import StrategySessionClose
from ati_shared_sdk.common.session_risk import (
    ExchangeSession, SessionCalendar, SessionPolicyError, historical_session_liquidation,
    no_overnight_rule_params, session_entry_time, session_utc,
)


def configure(execution: Any, risk_spec: Mapping[str, Any], *, default_symbol: str | None = None) -> None:
    """Bind an effective Risk snapshot without changing persisted request/specs."""
    object.__setattr__(execution, "_no_overnight_params", no_overnight_rule_params(risk_spec))
    object.__setattr__(execution, "_session_default_symbol", default_symbol)


def _limits(execution: Any) -> Mapping[str, Any]:
    value = getattr(execution, "hardLimits", None)
    return value if isinstance(value, Mapping) else {}


def _calendar(execution: Any, *, strategy: bool = False, symbol: str | None = None) -> SessionCalendar:
    field = "noOvernightSessionWindows" if strategy else "researchSessionWindows"
    rows = getattr(execution, field, None)
    symbol = symbol or getattr(execution, "_session_default_symbol", None)
    cache = getattr(execution, "_session_policy_calendars", None)
    if cache is None:
        cache = {}
        object.__setattr__(execution, "_session_policy_calendars", cache)
    key = (field, symbol)
    cached = cache.get(key)
    if cached is None or cached[0] is not rows:
        cached = (rows, SessionCalendar(rows, symbol=symbol))
        cache[key] = cached
    return cached[1]



def research_session(execution: Any, timestamp: Any, timeframe: str, *,
                     symbol: str | None = None) -> ExchangeSession | None:
    """Resolve an immutable research calendar using the shared SDK semantics."""
    return _calendar(execution, symbol=symbol).at(timestamp, timeframe)


def _policies(execution: Any, *, symbol: str | None = None, liquidation_only: bool = False):
    limits = _limits(execution)
    if limits.get("overnightAllowed") is False or (not liquidation_only and limits.get("rthOnly") is True):
        yield _calendar(execution, symbol=symbol), {}, "research.frozen.overnight"
    source_close = getattr(execution, "strategySessionClose", None)
    if source_close is not None:
        source_close = StrategySessionClose.model_validate(source_close)
        yield _calendar(execution, strategy=True, symbol=symbol), source_close.model_dump(), "strategy.session_close"
    params = getattr(execution, "_no_overnight_params", None)
    if params is not None:
        if params.get('fixedSession') is not None:
            from ati_shared_sdk.common.fixed_session import FixedSessionClock
            clock = FixedSessionClock(params['fixedSession'])
        else:
            clock = _calendar(execution, strategy=True, symbol=symbol)
        yield clock, params, "no_overnight_positions"


def entry_time(execution: Any, timestamp: Any, timeframe: str, *, at_close: bool = False,
               symbol: str | None = None) -> datetime | None:
    result = session_utc(timestamp)
    for calendar, params, _ in _policies(execution, symbol=symbol):
        admitted = session_entry_time(calendar, timestamp, timeframe, at_close=at_close,
            no_entry_before_close_minutes=params.get("noEntryBeforeCloseMinutes", 0),
            force_close_before_close_minutes=params.get("forceCloseBeforeCloseMinutes", 0))
        if admitted is None:
            return None
        result = admitted
    return result


def pending_entry_allowed(execution: Any, submitted: Any, timestamp: Any, timeframe: str,
                          *, symbol: str | None = None, order_type: str = "MKT") -> bool:
    """Expired entries cannot resurrect at the next session's first bar."""
    if entry_time(execution, timestamp, timeframe, symbol=symbol) is None:
        return False
    # A limit touch inferred from full OHLC has no finer causal timestamp.
    # Cancel it if the bar straddles the admission deadline.
    if str(order_type).upper() in {"LMT", "LIMIT"} and entry_time(
            execution, timestamp, timeframe, at_close=True, symbol=symbol) is None:
        return False
    for calendar, params, _ in _policies(execution, symbol=symbol):
        old_session = calendar.at(submitted, timeframe)
        current_session = calendar.at(timestamp, timeframe)
        if old_session is None or current_session != old_session:
            return False
        if session_entry_time(calendar, submitted, timeframe,
                no_entry_before_close_minutes=params.get("noEntryBeforeCloseMinutes", 0),
                force_close_before_close_minutes=params.get("forceCloseBeforeCloseMinutes", 0)) is None:
            return False
    return True


def liquidation(execution: Any, bar: Mapping[str, Any], timeframe: str, position_entry: Any,
                *, symbol: str | None = None) -> dict | None:
    exits = []
    for calendar, params, rule_id in _policies(execution, symbol=symbol, liquidation_only=True):
        price_policy = params.get("liquidationPricePolicy") if rule_id == "strategy.session_close" else None
        candidate = historical_session_liquidation(calendar, bar, timeframe, position_entry,
            force_close_before_close_minutes=params.get("forceCloseBeforeCloseMinutes", 0),
            deadline_bar_open=(price_policy == "deadline_bar_open" or (
                price_policy is None and getattr(execution, "researchObservedBarPolicy", None) is not None)),
            require_deadline_close=price_policy == "deadline_bar_close")
        if candidate is not None:
            exits.append({**candidate, "ruleId": rule_id, "reason": "no_overnight_positions"}
                         if params else {"timestamp": candidate["timestamp"], "price": candidate["price"]})
    return min(exits, key=lambda item: item["timestamp"]) if exits else None


def assert_complete(execution: Any, position_entry: Any, timeframe: str, requested_end: Any,
                    *, symbol: str | None = None) -> None:
    """A missing tail must not become a successful end-of-window flatten."""
    for calendar, params, _ in _policies(execution, symbol=symbol, liquidation_only=True):
        session = calendar.at(position_entry, timeframe)
        if session is None:
            raise SessionPolicyError("POSITION_SESSION_MISSING", "position entry has no frozen exchange session")
        cutoff = session.closed - timedelta(minutes=params.get("forceCloseBeforeCloseMinutes", 0))
        if session_utc(requested_end) >= cutoff:
            raise SessionPolicyError("SESSION_LIQUIDATION_MISSED",
                "historical replay ended with an open position and no observable session-cutoff liquidation")


def runtime_context(execution: Any, timeframe: str, *, symbol: str | None = None) -> dict[str, Any]:
    rows = getattr(execution, "noOvernightSessionWindows", None)
    if rows is not None:
        try:
            rows = _calendar(execution, strategy=True, symbol=symbol)
        except SessionPolicyError:
            # Preserve the SDK's fail-closed result for invalid calendars.
            # Unrelated rules must not fail while building their context.
            pass
    return {"sessionWindows": rows,
            "hasOpenPosition": False, "timeframe": timeframe}


def liquidation_evidence(result: Mapping[str, Any]) -> dict[str, Any]:
    """Serializable causal price provenance for native trade reports."""
    return {key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in result.items()}


def is_bar_open_liquidation(result: Mapping[str, Any], bar: Mapping[str, Any]) -> bool:
    """Only an opening-price fill precedes pending fills/intrabar decisions."""
    return result.get("priceSource") == "open" or result["timestamp"] == session_utc(
        bar.get("timestamp") or bar.get("time"))

