"""Shared runtime risk rule semantics for Strategy Spec and Studio runners."""

from __future__ import annotations

import math
from datetime import UTC, datetime, time, timedelta
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .session_risk import (
    SessionPolicyError,
    historical_session_liquidation,
    normalize_no_overnight_params,
    session_calendar,
    session_cutoff,
    session_utc,
)
from .symbols import extract_known_symbol_root
from .workflow_timeframes import workflow_timeframe_seconds


SUPPORTED_RUNTIME_RISK_RULE_SCOPES: dict[str, frozenset[str]] = {
    "daily_trade_limit": frozenset({"preEntry"}),
    "time_window_gate": frozenset({"preEntry"}),
    "market_close_protection": frozenset({"preEntry", "position"}),
    "no_overnight_positions": frozenset({"preEntry", "position"}),
    "loss_streak_gate": frozenset({"preEntry"}),
    "event_blackout_gate": frozenset({"preEntry"}),
    "cooldown_after_order": frozenset({"preEntry", "order", "position", "account", "global"}),
    "entry_location_gate": frozenset({"preEntry"}),
    "market_data_freshness_gate": frozenset({"preEntry"}),
    "regime_filter_gate": frozenset({"preEntry"}),
    "max_order_quantity": frozenset({"order"}),
    "max_notional": frozenset({"order"}),
    "max_risk_per_trade": frozenset({"order"}),
    "duplicate_order_guard": frozenset({"order"}),
    "slippage_guard": frozenset({"order"}),
    "stale_quote_reject": frozenset({"order"}),
    "limit_price_band": frozenset({"order"}),
    "daily_max_loss": frozenset({"account"}),
    "max_open_positions": frozenset({"position"}),
    "max_symbol_position": frozenset({"position"}),
    "reduce_on_risk_score": frozenset({"position"}),
    "max_unrealized_loss": frozenset({"position"}),
    "max_position_age": frozenset({"position"}),
    "max_drawdown": frozenset({"account"}),
    "max_margin_usage": frozenset({"account"}),
    "global_halt": frozenset({"account"}),
    "loss_streak_days": frozenset({"account"}),
    "feature_predicate_gate": frozenset({"preEntry"}),
    "reference_stop_distance_band": frozenset({"preEntry", "order"}),
    "risk_budget_position_sizing": frozenset({"order"}),
    "pending_order_max_age": frozenset({"pendingOrder"}),
    "pending_order_reference_invalidation": frozenset({"pendingOrder"}),
    "cooldown_after_realized_loss": frozenset({"preEntry"}),
    "period_loss_budget": frozenset({"account", "preEntry"}),
    "equity_floor": frozenset({"account", "preEntry"}),
    "period_loss_limit": frozenset({"account", "preEntry"}),
    "period_profit_cap": frozenset({"account", "preEntry"}),
    "period_profit_objective": frozenset({"account"}),
    "best_period_ratio": frozenset({"account"}),
    "minimum_active_periods": frozenset({"account"}),
    "position_limit": frozenset({"order", "position"}),
    "event_exposure_limit": frozenset({"preEntry", "order", "account"}),
    "payout_cycle_gate": frozenset({"account"}),
}
SUPPORTED_RUNTIME_RISK_RULE_TYPES: frozenset[str] = frozenset(SUPPORTED_RUNTIME_RISK_RULE_SCOPES)


# Shared adapter-context contract. Rule semantics and legal scopes remain in
# SUPPORTED_RUNTIME_RISK_RULE_SCOPES. Unknown requirements fail closed.
RUNTIME_RISK_CONTEXT_REQUIREMENTS: dict[str, frozenset[str]] = {
    kind: frozenset({"unclassified_context"})
    for kind in SUPPORTED_RUNTIME_RISK_RULE_SCOPES
}
RUNTIME_RISK_CONTEXT_REQUIREMENTS.update({
    "daily_trade_limit": frozenset({"entry_counts"}),
    "time_window_gate": frozenset({"clock"}),
    "market_close_protection": frozenset({"session_calendar"}),
    "no_overnight_positions": frozenset({"session_calendar"}),
    "max_position_age": frozenset({"position_lifecycle"}),
    "max_unrealized_loss": frozenset({"position_lifecycle"}),
    "pending_order_max_age": frozenset({"pending_order_lifecycle"}),
    "cooldown_after_order": frozenset({"order_history"}),
    "cooldown_after_realized_loss": frozenset({"realized_loss_history"}),
    "max_order_quantity": frozenset({"entry_quantity"}),
    "max_risk_per_trade": frozenset({"entry_quantity", "causal_stop_context"}),
    "max_open_positions": frozenset({"positions"}),
    "max_symbol_position": frozenset({"positions", "entry_quantity"}),
})


def coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        token = value.strip().lower()
        if not token:
            return default
        return token in {"1", "true", "yes", "on"}
    return bool(value)


def coerce_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        token = value.strip()
        if not token:
            return default
        try:
            return float(token)
        except ValueError:
            return default
    return default


def first_float_param(mapping: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key in mapping:
            value = coerce_float(mapping.get(key))
            if value is not None:
                return value
    return None


def string_set(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        items = [str(item) for item in value]
    else:
        items = [str(value)]
    return {item.strip().lower() for item in items if item.strip()}


def parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def utc_trade_day_key(value: Any) -> str | None:
    """Canonical key for existing UTC-calendar-day trade-limit counters.

    Input representation must never change the limit bucket. Naive legacy
    signal timestamps are UTC, consistent with parse_dt. Exchange trading-day
    rollovers and report-local dates are separate contracts.
    """
    parsed = parse_dt(value)
    return parsed.astimezone(UTC).date().isoformat() if parsed is not None else None


def timestamp_iso(value: Any) -> str | None:
    parsed = parse_dt(value)
    if parsed is not None:
        return parsed.astimezone(UTC).isoformat()
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_local_time(value: Any) -> time | None:
    if isinstance(value, time):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


def no_overnight_positions_state(
    timestamp: Any,
    params: Mapping[str, Any],
    *,
    session_windows: Any,
    position_entry: Any = None,
    timeframe: str = "1m",
    symbol: str | None = None,
) -> dict[str, Any]:
    """Evaluate one authoritative exchange calendar without a wall-clock fallback.

    Position callers pass the actual position entry timestamp, including after a
    restart. This anchors liquidation to its original session rather than
    incorrectly making an overnight position safe when a new session opens.
    """
    metrics: dict[str, Any] = {"symbol": symbol, "calendarSource": "explicit_session_windows"}
    try:
        values = normalize_no_overnight_params(params)
        metrics.update(values)
        moment = session_utc(timestamp)
        metrics["timestamp"] = moment.isoformat()
        if values.get('fixedSession') is not None:
            from .fixed_session import FixedSessionClock
            calendar = FixedSessionClock(values['fixedSession'])
            metrics['calendarSource'] = 'user_fixed_session_clock'
        else:
            calendar = session_calendar(session_windows, symbol=symbol)
        if position_entry is not None and session_utc(position_entry) > moment:
            raise SessionPolicyError("POSITION_TIMESTAMP_INVALID", "position entry is later than the current risk observation")
        current = calendar.at(moment, timeframe)
        session = calendar.at(position_entry, timeframe) if position_entry is not None else current
        if session is None:
            code = "POSITION_SESSION_MISSING" if position_entry is not None else "OUTSIDE_EXCHANGE_SESSION"
            if position_entry is not None:
                raise SessionPolicyError(code, "position entry has no frozen exchange session")
            return {
                "evaluated": True, "entryBlocked": True, "forceCloseDue": True,
                "reason": "timestamp is outside the selected exchange sessions",
                "reasonCode": code, "metrics": {**metrics, "reasonCode": code},
            }
        no_entry_cutoff = session_cutoff(session.closed, values["noEntryBeforeCloseMinutes"])
        force_close_cutoff = session_cutoff(session.closed, values["forceCloseBeforeCloseMinutes"])
        metrics.update({
            "sessionOpen": session.opened.isoformat(),
            "sessionClose": session.closed.isoformat(),
            "noEntryCutoff": no_entry_cutoff.isoformat(),
            "forceCloseCutoff": force_close_cutoff.isoformat(),
            "positionEntry": session_utc(position_entry).isoformat() if position_entry is not None else None,
        })
        if force_close_cutoff < session.opened:
            raise SessionPolicyError("SESSION_CUTOFF_INVALID", "force-close cutoff precedes this exchange session")
        due = moment >= force_close_cutoff
        outside = current is None or current != session
        paused = (current is not None and bool(current.matching_intervals)
                  and not (timeframe == "1d" and moment == current.label)
                  and not current.is_matching(moment))
        blocked = outside or paused or moment >= no_entry_cutoff
        code = ("SESSION_LIQUIDATION_DUE" if due else
                "SESSION_MATCHING_PAUSED" if paused else
                "SESSION_ENTRY_CUTOFF" if blocked else "SESSION_ALLOWED")
        return {
            "evaluated": True,
            "entryBlocked": blocked,
            "forceCloseDue": due,
            "reason": "position must be flattened by its exchange session cutoff" if due else "new entries are blocked during the scheduled matching pause" if paused else "new entries are blocked by the exchange session cutoff" if blocked else "inside the selected exchange session",
            "reasonCode": code,
            "metrics": {**metrics, "reasonCode": code},
        }
    except SessionPolicyError as exc:
        return {
            "evaluated": False, "entryBlocked": True, "forceCloseDue": True,
            "reason": str(exc), "reasonCode": exc.code,
            "metrics": {**metrics, "reasonCode": exc.code},
        }


def historical_no_overnight_positions_exit(
    bar: Mapping[str, Any],
    timeframe: str,
    params: Mapping[str, Any],
    *,
    session_windows: Any,
    position_entry: Any,
    symbol: str | None = None,
) -> dict[str, Any] | None:
    values = normalize_no_overnight_params(params)
    return historical_session_liquidation(
        session_windows, bar, timeframe, position_entry,
        force_close_before_close_minutes=values["forceCloseBeforeCloseMinutes"],
        symbol=symbol,
    )


def evaluate_no_overnight_positions_rule(
    *, rule_id: str, scope: str, signal: Mapping[str, Any],
    params: Mapping[str, Any], runtime_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    context = dict(runtime_context or {})
    execution = context.get("execution")
    rows = context.get("sessionWindows", context.get("noOvernightSessionWindows", context.get("researchSessionWindows")))
    if rows is None and execution is not None:
        if isinstance(execution, Mapping):
            rows = execution.get("noOvernightSessionWindows", execution.get("researchSessionWindows"))
        else:
            rows = getattr(execution, "noOvernightSessionWindows", None)
            if rows is None:
                rows = getattr(execution, "researchSessionWindows", None)
    entered = context.get("positionEntry", context.get("entryTimestamp", signal.get("positionEntry", signal.get("entryTimestamp"))))
    entry_evaluation = scope == "preEntry" or context.get("hasOpenPosition") is False
    state = no_overnight_positions_state(
        signal.get("timestamp", context.get("timestamp")), params,
        session_windows=rows, position_entry=None if entry_evaluation else entered,
        timeframe=str(context.get("timeframe") or signal.get("timeframe") or "1m"),
        symbol=str(signal.get("symbol") or context.get("symbol") or "").strip().upper() or None,
    )
    # A live position without a known entry session cannot be declared safe.
    # Historical callers use the strict price helper, which raises instead of
    # manufacturing a liquidation from an unknown or next-session bar.
    if not entry_evaluation and entered is None and state.get("evaluated"):
        state.update(evaluated=False, forceCloseDue=True, reason="position entry timestamp is required for session risk", reasonCode="POSITION_SESSION_MISSING")
        state["metrics"]["reasonCode"] = "POSITION_SESSION_MISSING"
    blocked = bool(state.get("entryBlocked" if entry_evaluation else "forceCloseDue"))
    return {
        "ruleId": rule_id, "type": "no_overnight_positions", "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": state["reason"], "reasonCode": state["reasonCode"],
        "metrics": {**state["metrics"], "evaluated": bool(state.get("evaluated"))},
        "action": "flatten" if not entry_evaluation and blocked else None,
    }


def market_close_protection_state(
    timestamp: Any,
    params: Mapping[str, Any],
    *,
    symbol: str | None = None,
) -> dict[str, Any]:
    effective_params = market_close_protection_params(params, symbol=symbol)
    parsed = parse_dt(timestamp)
    timezone_name = str(effective_params.get("timezone") or effective_params.get("timeZone") or "").strip()
    close_time = parse_local_time(effective_params.get("marketCloseTime") or effective_params.get("closeTime"))
    reopen_time = parse_local_time(effective_params.get("marketReopenTime") or effective_params.get("reopenTime"))
    no_entry_minutes = coerce_float(
        effective_params.get("noEntryBeforeCloseMinutes", effective_params.get("blockEntryBeforeCloseMinutes")),
        60.0,
    )
    force_close_minutes = coerce_float(
        effective_params.get("forceCloseBeforeCloseMinutes", effective_params.get("flattenBeforeCloseMinutes")),
        30.0,
    )
    force_close_position = coerce_bool(effective_params.get("forceClosePosition"), True)
    if parsed is None or close_time is None or not timezone_name:
        return {
            "evaluated": False,
            "reason": "market close protection requires timestamp, timezone, and market close time",
            "metrics": {
                "timestamp": timestamp,
                "timezone": timezone_name,
                "symbol": symbol,
                "marketCloseTime": str(effective_params.get("marketCloseTime") or effective_params.get("closeTime") or ""),
                "marketReopenTime": str(effective_params.get("marketReopenTime") or effective_params.get("reopenTime") or ""),
                "noEntryBeforeCloseMinutes": no_entry_minutes,
                "forceCloseBeforeCloseMinutes": force_close_minutes,
                "forceClosePosition": force_close_position,
            },
        }
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return {
            "evaluated": False,
            "reason": f"unknown market close protection timezone: {timezone_name}",
            "metrics": {
                "timestamp": parsed.astimezone(UTC).isoformat(),
                "timezone": timezone_name,
                "symbol": symbol,
                "marketCloseTime": close_time.isoformat(timespec="minutes"),
                "noEntryBeforeCloseMinutes": no_entry_minutes,
                "forceCloseBeforeCloseMinutes": force_close_minutes,
                "forceClosePosition": force_close_position,
            },
        }
    local_dt = parsed.astimezone(timezone)
    close_dt = datetime.combine(local_dt.date(), close_time, timezone)
    reopen_dt = datetime.combine(local_dt.date(), reopen_time, timezone) if reopen_time is not None else None
    if reopen_dt is not None and reopen_dt <= close_dt:
        reopen_dt += timedelta(days=1)
    if local_dt > close_dt and reopen_dt is not None and local_dt >= reopen_dt:
        close_dt += timedelta(days=1)
        reopen_dt += timedelta(days=1)
    elif local_dt > close_dt and reopen_dt is None:
        close_dt += timedelta(days=1)
    no_entry_cutoff = close_dt - timedelta(minutes=max(no_entry_minutes or 0.0, 0.0))
    force_close_cutoff = close_dt - timedelta(minutes=max(force_close_minutes or 0.0, 0.0))
    in_closed_window = reopen_dt is not None and close_dt <= local_dt < reopen_dt
    entry_blocked = local_dt >= no_entry_cutoff or in_closed_window
    force_close_due = force_close_position and (local_dt >= force_close_cutoff or in_closed_window)
    return {
        "evaluated": True,
        "entryBlocked": entry_blocked,
        "forceCloseDue": force_close_due,
        "reason": (
            "inside force-close window"
            if force_close_due
            else "inside no-entry window"
            if entry_blocked
            else "outside market close protection window"
        ),
        "metrics": {
            "timestamp": parsed.astimezone(UTC).isoformat(),
            "localTimestamp": local_dt.isoformat(),
            "timezone": timezone_name,
            "symbol": symbol,
            "marketCloseTime": close_time.isoformat(timespec="minutes"),
            "marketReopenTime": reopen_time.isoformat(timespec="minutes") if reopen_time is not None else None,
            "marketCloseAt": close_dt.isoformat(),
            "marketReopenAt": reopen_dt.isoformat() if reopen_dt is not None else None,
            "noEntryCutoff": no_entry_cutoff.isoformat(),
            "forceCloseCutoff": force_close_cutoff.isoformat(),
            "inClosedWindow": in_closed_window,
            "noEntryBeforeCloseMinutes": no_entry_minutes,
            "forceCloseBeforeCloseMinutes": force_close_minutes,
            "forceClosePosition": force_close_position,
        },
    }


def historical_market_close_protection_exit(
    bar: Mapping[str, Any],
    timeframe: str,
    params: Mapping[str, Any],
    *,
    symbol: str | None = None,
) -> dict[str, Any] | None:
    """Return a causal pre-close liquidation for a historical OHLC bar.

    If a bar spans the configured force-close cutoff, waiting for its close
    would record a liquidation at or after the provider deadline. The only
    causally available price before the cutoff is that bar's opening price.
    """

    timestamp = parse_dt(bar.get("timestamp") or bar.get("time"))
    if timestamp is None:
        return None
    explicit_end = parse_dt(bar.get("end")) if bar.get("end") is not None else None
    seconds = workflow_timeframe_seconds(timeframe)
    observation_end = explicit_end or (
        timestamp + timedelta(seconds=seconds)
        if seconds is not None and seconds > 0
        else timestamp
    )
    state = market_close_protection_state(observation_end, params, symbol=symbol)
    if not bool(state.get("evaluated") and state.get("forceCloseDue")):
        return None
    try:
        price = float(bar.get("open"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return {
        "timestamp": timestamp,
        "price": price,
        "protectionEvaluatedAt": observation_end,
        "state": state,
    }


def market_close_protection_params(params: Mapping[str, Any], *, symbol: str | None = None) -> dict[str, Any]:
    normalized_symbol = str(symbol or "").strip().upper()
    sessions = params.get("sessions")
    if isinstance(sessions, Sequence) and not isinstance(sessions, (str, bytes, bytearray)):
        wildcard: Mapping[str, Any] | None = None
        for item in sessions:
            if not isinstance(item, Mapping):
                continue
            session_symbols = string_set(item.get("symbols", item.get("symbol")))
            if not session_symbols:
                wildcard = item
                continue
            if normalized_symbol and normalized_symbol.lower() in session_symbols:
                return {**dict(params), **dict(item)}
        if wildcard is not None:
            return {**dict(params), **dict(wildcard)}
    return dict(params)


def order_quantity(signal: Mapping[str, Any], *, default_quantity: float = 1.0) -> float:
    quantity = first_float_param(
        signal,
        "riskAdjustedQuantity",
        "quantity",
        "targetQuantity",
        "intendedQty",
        "size",
    )
    return abs(quantity if quantity is not None else default_quantity)


def evaluate_runtime_risk_rule(
    rule: Mapping[str, Any],
    *,
    scope: str,
    signal: Mapping[str, Any],
    default_quantity: float = 1.0,
    symbols: Sequence[str] = (),
    trade_count_by_day: Mapping[str, int] | None = None,
    last_order_by_key: Mapping[str, datetime] | None = None,
    positions_by_symbol: Mapping[str, float] | None = None,
    point_value_resolver: Callable[[str], float | None] | None = None,
    runtime_context: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    rule_type = str(rule.get("type") or rule.get("ruleType") or "").strip()
    rule_id = str(rule.get("ruleId") or rule.get("rule_id") or "").strip()
    params = dict(rule.get("params") or rule.get("config") or {}) if isinstance(rule.get("params") or rule.get("config"), Mapping) else {}
    context = {
        "signal": dict(signal),
        **dict(runtime_context or {}),
    }
    if scope in {"preEntry", "position"} and rule_type == "no_overnight_positions":
        if rule.get("enabled") is False:
            return None
        return evaluate_no_overnight_positions_rule(
            rule_id=rule_id, scope=scope, signal=signal,
            params=rule.get("params", rule.get("config", {})),
            runtime_context=runtime_context,
        )
    if scope == "preEntry" and rule_type == "feature_predicate_gate":
        return evaluate_feature_predicate_gate(rule_id, rule_type, scope, context, params)
    if scope in {"preEntry", "order"} and rule_type == "reference_stop_distance_band":
        return evaluate_reference_stop_distance_band(rule_id, rule_type, scope, context, params)
    if scope == "order" and rule_type == "risk_budget_position_sizing":
        return evaluate_risk_budget_position_sizing(
            rule_id,
            rule_type,
            scope,
            context,
            params,
            point_value_resolver=point_value_resolver,
        )
    if scope == "pendingOrder" and rule_type == "pending_order_max_age":
        return evaluate_pending_order_max_age(rule_id, rule_type, scope, context, params)
    if scope == "pendingOrder" and rule_type == "pending_order_reference_invalidation":
        return evaluate_pending_order_reference_invalidation(rule_id, rule_type, scope, context, params)
    if scope == "preEntry" and rule_type == "cooldown_after_realized_loss":
        return evaluate_cooldown_after_realized_loss(rule_id, rule_type, scope, context, params)
    if scope in {"account", "preEntry"} and rule_type == "period_loss_budget":
        return evaluate_period_loss_budget(rule_id, rule_type, scope, context, params)
    if scope in {"account", "preEntry"} and rule_type == "equity_floor":
        return evaluate_equity_floor(rule_id, rule_type, scope, context, params)
    if scope in {"account", "preEntry"} and rule_type == "period_loss_limit":
        return evaluate_period_loss_limit(rule_id, rule_type, scope, context, params)
    if scope in {"account", "preEntry"} and rule_type == "period_profit_cap":
        return evaluate_period_profit_cap(rule_id, rule_type, scope, context, params)
    if scope == "account" and rule_type == "period_profit_objective":
        return evaluate_period_profit_objective(rule_id, rule_type, scope, context, params)
    if scope == "account" and rule_type == "best_period_ratio":
        return evaluate_best_period_ratio(rule_id, rule_type, scope, context, params)
    if scope == "account" and rule_type == "minimum_active_periods":
        return evaluate_minimum_active_periods(rule_id, rule_type, scope, context, params)
    if scope in {"order", "position"} and rule_type == "position_limit":
        return evaluate_position_limit(rule_id, rule_type, scope, context, params, default_quantity=default_quantity)
    if scope in {"preEntry", "order", "account"} and rule_type == "event_exposure_limit":
        return evaluate_event_exposure_limit(rule_id, rule_type, scope, context, params)
    if scope == "account" and rule_type == "payout_cycle_gate":
        return evaluate_payout_cycle_gate(rule_id, rule_type, scope, context, params)
    if scope == "preEntry" and rule_type == "daily_trade_limit":
        return evaluate_daily_trade_limit_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            trade_count_by_day=trade_count_by_day or {},
            reserved_entry_count_by_day=context.get("reservedEntryCountsByDay") or {},
            timezone_name=context.get("tradingTimezone") or "UTC",
            session_day=context.get("dailyTradeDate"),
        )
    if scope == "preEntry" and rule_type == "time_window_gate":
        return evaluate_time_window_gate_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope in {"preEntry", "position"} and rule_type == "market_close_protection":
        return evaluate_market_close_protection_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "preEntry" and rule_type == "loss_streak_gate":
        return evaluate_loss_streak_gate_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "preEntry" and rule_type == "event_blackout_gate":
        return evaluate_event_blackout_gate_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if rule_type == "cooldown_after_order":
        return evaluate_cooldown_after_order_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            last_order_by_key=last_order_by_key or {},
        )
    if scope == "preEntry" and rule_type == "entry_location_gate":
        return evaluate_entry_location_gate_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            default_quantity=default_quantity,
        )
    if scope == "preEntry" and rule_type == "market_data_freshness_gate":
        return evaluate_market_data_freshness_gate_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "preEntry" and rule_type == "regime_filter_gate":
        return evaluate_regime_filter_gate_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "order" and rule_type == "max_order_quantity":
        return evaluate_max_order_quantity_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            default_quantity=default_quantity,
        )
    if scope == "order" and rule_type == "max_notional":
        return evaluate_max_notional_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            default_quantity=default_quantity,
        )
    if scope == "order" and rule_type == "max_risk_per_trade":
        return evaluate_max_risk_per_trade_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            default_quantity=default_quantity,
            point_value_resolver=point_value_resolver,
            runtime_context=runtime_context,
        )
    if scope == "order" and rule_type == "duplicate_order_guard":
        return evaluate_duplicate_order_guard_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            last_order_by_key=last_order_by_key or {},
        )
    if scope == "order" and rule_type == "slippage_guard":
        return evaluate_slippage_guard_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "order" and rule_type == "stale_quote_reject":
        return evaluate_stale_quote_reject_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "order" and rule_type == "limit_price_band":
        return evaluate_limit_price_band_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "account" and rule_type == "daily_max_loss":
        return evaluate_daily_max_loss_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "position" and rule_type == "max_open_positions":
        return evaluate_max_open_positions_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            positions_by_symbol=positions_by_symbol or {},
            symbols=symbols,
        )
    if scope == "position" and rule_type == "max_symbol_position":
        return evaluate_max_symbol_position_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            positions_by_symbol=positions_by_symbol or {},
            symbols=symbols,
            default_quantity=default_quantity,
        )
    if scope == "position" and rule_type == "reduce_on_risk_score":
        return evaluate_reduce_on_risk_score_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
            default_quantity=default_quantity,
        )
    if scope == "position" and rule_type == "max_unrealized_loss":
        return evaluate_max_unrealized_loss_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "position" and rule_type == "max_position_age":
        return evaluate_max_position_age_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "account" and rule_type == "max_drawdown":
        return evaluate_max_drawdown_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "account" and rule_type == "max_margin_usage":
        return evaluate_max_margin_usage_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "account" and rule_type == "global_halt":
        return evaluate_global_halt_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    if scope == "account" and rule_type == "loss_streak_days":
        return evaluate_loss_streak_days_rule(
            rule_id=rule_id,
            rule_type=rule_type,
            scope=scope,
            signal=signal,
            params=params,
        )
    return None


def _runtime_decision(rule_id: str, rule_type: str, scope: str, *, allowed: bool, reason: str, metrics: Mapping[str, Any], action: str | None = None) -> dict[str, Any]:
    return {"ruleId": rule_id, "type": rule_type, "scope": scope, "decision": "allow" if allowed else "block", "action": action or ("ALLOW" if allowed else "BLOCK"), "reason": reason, "metrics": dict(metrics)}


def _path_get(payload: Mapping[str, Any], path: str) -> Any:
    current: Any = payload
    for token in str(path or "").strip("$.").split("."):
        if not token: continue
        if not isinstance(current, Mapping) or token not in current: return None
        current = current[token]
    return current


def _compare(left: Any, operator: str, right: Any) -> bool:
    if operator == "is_present": return left is not None
    if operator == "is_true": return left is True
    if operator == "is_false": return left is False
    if left is None or right is None: return False
    if operator == "eq": return left == right
    if operator == "neq": return left != right
    try:
        if operator == "gt": return left > right
        if operator == "gte": return left >= right
        if operator == "lt": return left < right
        if operator == "lte": return left <= right
        return False
    except TypeError:
        return False


def evaluate_feature_predicate_gate(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    feature = str(params.get("feature") or "").strip()
    path = str(params.get("path") or params.get("leftPath") or (f"signal.metadata.{feature}" if feature else "signalFeatureSnapshot"))
    left = _path_get(context, path)
    operator = str(params.get("operator") or "is_true")
    right = params.get("value") if "value" in params else _path_get(context, str(params.get("rightPath") or ""))
    allowed = _compare(left, operator, right)
    return _runtime_decision(rule_id, rule_type, scope, allowed=allowed, reason="feature predicate passed" if allowed else "feature predicate blocked entry", metrics={"path": path, "operator": operator, "left": left, "right": right})


def evaluate_reference_stop_distance_band(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    signal = context.get("signal") if isinstance(context.get("signal"), Mapping) else {}
    reference_name = str(params.get("reference") or "structureExtreme").strip() or "structureExtreme"
    reference_path = str(params.get("referencePath") or f"signal.referenceLevels.{reference_name}")
    reference = coerce_float(_path_get(context, reference_path))
    entry = coerce_float(signal.get("entryPrice") or signal.get("price"))
    side = str(signal.get("side") or "long").lower()
    is_long = side in {"buy", "long"}
    tick_size = coerce_float(_path_get(context, "instrument.tickSize"), coerce_float(params.get("tickSize"), 0.25)) or 0.25
    buffer_ticks = coerce_float(params.get("bufferTicks"), 0.0) or 0.0
    atr = coerce_float(_path_get(context, "market.atr"))
    if reference is None or entry is None:
        return _runtime_decision(rule_id, rule_type, scope, allowed=False, action="BLOCK", reason="required stop reference or entry price is missing", metrics={"referencePath": reference_path, "reference": reference, "entryPrice": entry})
    effective_stop = reference - buffer_ticks * tick_size if is_long else reference + buffer_ticks * tick_size
    distance = entry - effective_stop if is_long else effective_stop - entry
    min_points = coerce_float(params.get("minPoints"), 0.0) or 0.0
    max_points = coerce_float(params.get("maxPoints"))
    min_atr = coerce_float(params.get("minAtrMultiple"), 0.0) or 0.0
    max_atr = coerce_float(params.get("maxAtrMultiple"))
    allowed = (
        distance > 0
        and distance >= min_points
        and (max_points is None or distance <= max_points)
        and (atr is None or distance >= atr * min_atr)
        and (atr is None or max_atr is None or distance <= atr * max_atr)
    )
    if allowed:
        reason = "reference stop distance passed"
    elif distance <= 0:
        direction = "below" if is_long else "above"
        reason = f"{str(signal.get('side') or 'position').upper()} reference stop must be {direction} entry price"
    else:
        reason = "reference stop distance is outside the allowed band"
    return _runtime_decision(rule_id, rule_type, scope, allowed=allowed, reason=reason, metrics={"effectiveStopPrice": effective_stop, "riskDistance": distance, "referencePrice": reference, "atr": atr, "minPoints": min_points, "maxPoints": max_points})


def evaluate_risk_budget_position_sizing(
    rule_id: str,
    rule_type: str,
    scope: str,
    context: Mapping[str, Any],
    params: Mapping[str, Any],
    *,
    point_value_resolver: Callable[[str], float | None] | None = None,
) -> dict[str, Any]:
    signal = context.get("signal") if isinstance(context.get("signal"), Mapping) else {}
    equity = coerce_float(_path_get(context, "account.equity"))
    distance = coerce_float(_path_get(context, "risk.riskDistance")) or coerce_float(_path_get(context, "signal.riskDistance"))
    if distance is None:
        entry = coerce_float(signal.get("entryPrice") or signal.get("price"))
        reference_name = str(params.get("reference") or "structureExtreme").strip() or "structureExtreme"
        reference_path = str(params.get("referencePath") or f"signal.referenceLevels.{reference_name}")
        reference = coerce_float(_path_get(context, reference_path))
        side = str(signal.get("side") or "long").lower()
        if entry is not None and reference is not None:
            distance = entry - reference if side in {"buy", "long"} else reference - entry
    point_value = coerce_float(_path_get(context, "instrument.pointValue")) or coerce_float(params.get("pointValue"))
    if point_value is None and point_value_resolver is not None:
        point_value = coerce_float(point_value_resolver(str(signal.get("symbol") or "")))
    risk_pct = coerce_float(params.get("riskPct"), 0.0) or 0.0
    fixed_budget = coerce_float(params.get("riskBudget"))
    costs = (coerce_float(params.get("commissionPerUnit"), 0.0) or 0.0) + (coerce_float(params.get("slippagePerUnit"), 0.0) or 0.0)
    invalid_reason: str | None = None
    if distance is None:
        invalid_reason = "risk-budget sizing risk distance is missing"
    elif distance <= 0:
        invalid_reason = "risk-budget sizing risk distance must be positive"
    elif point_value is None:
        invalid_reason = "risk-budget sizing point value is missing"
    elif point_value <= 0:
        invalid_reason = "risk-budget sizing point value must be positive"
    elif fixed_budget is None and (equity is None or equity <= 0):
        invalid_reason = "risk-budget sizing account equity must be positive when fixed risk budget is not set"
    elif fixed_budget is None and risk_pct <= 0:
        invalid_reason = "risk-budget sizing riskPct must be positive when fixed risk budget is not set"
    if invalid_reason is not None:
        return _runtime_decision(rule_id, rule_type, scope, allowed=False, reason=invalid_reason, metrics={"equity": equity, "riskDistance": distance, "pointValue": point_value, "riskPct": risk_pct, "riskBudget": fixed_budget})
    risk_budget = fixed_budget if fixed_budget is not None else equity * risk_pct
    per_unit = distance * point_value + costs
    quantity = int(risk_budget // per_unit)
    max_quantity = int(coerce_float(params.get("maxQuantity"), quantity) or quantity)
    quantity = min(quantity, max_quantity)
    return _runtime_decision(rule_id, rule_type, scope, allowed=quantity >= 1, reason="risk-budget sizing passed" if quantity >= 1 else "risk budget cannot fund one unit", metrics={"riskBudget": risk_budget, "riskPerUnit": per_unit, "effectiveQuantity": quantity})


def evaluate_pending_order_max_age(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    pending = context.get("pendingOrder") if isinstance(context.get("pendingOrder"), Mapping) else {}
    current_bar = coerce_float(_path_get(context, "clock.barIndex"))
    created_bar = coerce_float(pending.get("createdBarIndex"))
    age_bars = current_bar - created_bar if current_bar is not None and created_bar is not None else None
    now = parse_dt(_path_get(context, "clock.timestamp"))
    created_at = parse_dt(pending.get("createdAt"))
    age_seconds = (now - created_at).total_seconds() if now and created_at else None
    max_bars = coerce_float(params.get("maxBars", params.get("maxAgeBars")))
    max_seconds = coerce_float(params.get("maxSeconds"))
    expired = (max_bars is not None and age_bars is not None and age_bars >= max_bars) or (max_seconds is not None and age_seconds is not None and age_seconds >= max_seconds)
    return _runtime_decision(rule_id, rule_type, scope, allowed=not expired, action="CANCEL_PENDING_ORDER" if expired else "ALLOW", reason="pending order expired" if expired else "pending order age passed", metrics={"ageBars": age_bars, "ageSeconds": age_seconds, "maxBars": max_bars, "maxSeconds": max_seconds})


def evaluate_pending_order_reference_invalidation(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    left_path = str(params.get("leftPath") or "market.price")
    right_path = str(params.get("rightPath") or "signal.referenceLevels.structureExtreme")
    operator = str(params.get("operator") or "lte")
    left, right = _path_get(context, left_path), _path_get(context, right_path)
    invalid = _compare(left, operator, right)
    return _runtime_decision(rule_id, rule_type, scope, allowed=not invalid, action="CANCEL_PENDING_ORDER" if invalid else "ALLOW", reason="pending order reference invalidated" if invalid else "pending order reference remains valid", metrics={"leftPath": left_path, "rightPath": right_path, "operator": operator, "left": left, "right": right})


def evaluate_cooldown_after_realized_loss(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    last_loss = parse_dt(_path_get(context, "lifecycle.lastRealizedLossAt"))
    now = parse_dt(_path_get(context, "clock.timestamp")) or parse_dt(_path_get(context, "signal.timestamp"))
    seconds = coerce_float(params.get("cooldownSeconds", params.get("seconds")), 0.0) or 0.0
    if now is None:
        return _runtime_decision(
            rule_id,
            rule_type,
            scope,
            allowed=False,
            reason="realized-loss cooldown cannot be evaluated without a current timestamp",
            metrics={"cooldownSeconds": seconds, "lastRealizedLossAt": timestamp_iso(last_loss)},
        )
    remaining = max(seconds - (now - last_loss).total_seconds(), 0.0) if now and last_loss else 0.0
    return _runtime_decision(rule_id, rule_type, scope, allowed=remaining <= 0, reason="realized-loss cooldown active" if remaining > 0 else "realized-loss cooldown passed", metrics={"cooldownSeconds": seconds, "remainingSeconds": remaining, "lastRealizedLossAt": timestamp_iso(last_loss)})


def evaluate_period_loss_budget(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    loss = abs(min(coerce_float(_path_get(context, "account.periodRealizedPnl"), 0.0) or 0.0, 0.0))
    limit = coerce_float(params.get("maxLoss"), 0.0) or 0.0
    breached = limit > 0 and loss >= limit
    return _runtime_decision(rule_id, rule_type, scope, allowed=not breached, action="HALT_NEW_ENTRIES" if breached else "ALLOW", reason="period loss budget breached" if breached else "period loss budget passed", metrics={"period": params.get("period", "day"), "timezone": params.get("timezone", "America/New_York"), "realizedLoss": loss, "maxLoss": limit})


def _first_context_float(context: Mapping[str, Any], *paths: str) -> float | None:
    for path in paths:
        value = coerce_float(_path_get(context, path))
        if value is not None:
            return value
    return None


def _classification(params: Mapping[str, Any]) -> str:
    return str(params.get("classification") or "local_guard").strip().lower()


def _not_evaluated_decision(
    rule_id: str,
    rule_type: str,
    scope: str,
    *,
    reason: str,
    metrics: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "not_evaluated",
        "action": "NONE",
        "reason": reason,
        "metrics": dict(metrics),
    }


def evaluate_equity_floor(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    equity = _first_context_float(
        context,
        "account.realtimeEquityAfterFees",
        "account.equityAfterFees",
        "account.equity",
        "signal.realtimeEquityAfterFees",
        "signal.equity",
    )
    floor = _first_context_float(context, "account.equityFloor", "account.lossLimitFloor", "signal.equityFloor")
    initial_balance = coerce_float(params.get("initialBalance"))
    amount = coerce_float(params.get("amount"))
    if floor is None and initial_balance is not None and amount is not None:
        floor = initial_balance - abs(amount)
    classification = _classification(params)
    if equity is None or floor is None:
        return _not_evaluated_decision(
            rule_id,
            rule_type,
            scope,
            reason="equity floor requires realtime equity and an effective floor",
            metrics={"classification": classification, "equity": equity, "equityFloor": floor},
        )
    operator = str(params.get("operator") or "lte").strip().lower()
    breached = _compare(equity, operator, floor)
    warning_buffer = coerce_float(params.get("warningBufferAmount"), 0.0) or 0.0
    liquidation_buffer = coerce_float(params.get("liquidationBufferAmount"), 0.0) or 0.0
    distance = equity - floor
    action = "FLATTEN_AND_HALT" if breached else "WARN" if distance <= warning_buffer else "ALLOW"
    return _runtime_decision(
        rule_id,
        rule_type,
        scope,
        allowed=not breached,
        action=action,
        reason="equity floor breached" if breached else "equity floor passed",
        metrics={
            "classification": classification,
            "equity": equity,
            "equityFloor": floor,
            "distanceToFloor": distance,
            "warningBufferAmount": warning_buffer,
            "liquidationBufferAmount": liquidation_buffer,
            "thresholdMode": params.get("thresholdMode", "fixed"),
        },
    )


def _period_net_pnl(context: Mapping[str, Any]) -> float | None:
    return _first_context_float(
        context,
        "account.periodNetPnl",
        "account.periodPnlAfterFees",
        "account.periodRealizedPnl",
        "signal.periodNetPnl",
        "signal.dailyPnl",
    )


def evaluate_period_loss_limit(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    pnl = _period_net_pnl(context)
    amount = coerce_float(params.get("amount"))
    classification = _classification(params)
    if pnl is None or amount is None or amount <= 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="period loss limit requires period net PnL and a positive amount", metrics={"classification": classification, "periodNetPnl": pnl, "amount": amount, "window": params.get("window")})
    breached = pnl <= -abs(amount)
    configured_action = str(params.get("action") or "").strip().lower()
    action = "FLATTEN_AND_LOCK_SESSION" if configured_action == "flatten_and_lock_session" else "HALT_NEW_ENTRIES"
    return _runtime_decision(rule_id, rule_type, scope, allowed=not breached, action=action if breached else "ALLOW", reason="period loss limit breached" if breached else "period loss limit passed", metrics={"classification": classification, "periodNetPnl": pnl, "amount": amount, "window": params.get("window")})


def evaluate_period_profit_cap(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    pnl = _period_net_pnl(context)
    amount = coerce_float(params.get("amount"))
    classification = _classification(params)
    if pnl is None or amount is None or amount <= 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="period profit cap requires period net PnL and a positive amount", metrics={"classification": classification, "periodNetPnl": pnl, "amount": amount, "window": params.get("window")})
    reached = pnl >= amount
    return _runtime_decision(rule_id, rule_type, scope, allowed=not reached, action="HALT_NEW_ENTRIES" if reached else "ALLOW", reason="period profit cap reached" if reached else "period profit cap passed", metrics={"classification": classification, "periodNetPnl": pnl, "amount": amount, "window": params.get("window")})


def evaluate_period_profit_objective(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    pnl = _period_net_pnl(context)
    amount = coerce_float(params.get("amount"))
    classification = _classification(params)
    if pnl is None or amount is None or amount <= 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="profit objective requires period net PnL and a positive amount", metrics={"classification": classification, "periodNetPnl": pnl, "amount": amount, "window": params.get("window")})
    met = pnl >= amount
    return _runtime_decision(rule_id, rule_type, scope, allowed=True, action="OBJECTIVE_MET" if met else "TRACK_OBJECTIVE", reason="profit objective met" if met else "profit objective not yet met", metrics={"classification": classification, "objectiveMet": met, "periodNetPnl": pnl, "amount": amount, "progressRatio": pnl / amount, "window": params.get("window")})


def evaluate_best_period_ratio(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    best_profit = _first_context_float(context, "account.bestPeriodProfit", "account.bestSessionProfit", "signal.bestPeriodProfit")
    total_profit = _first_context_float(context, "account.totalNetProfit", "account.periodNetPnl", "signal.totalNetProfit")
    max_ratio = coerce_float(params.get("maxRatio"))
    classification = _classification(params)
    if best_profit is None or total_profit is None or max_ratio is None or max_ratio <= 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="best-period ratio requires best profit, total profit, and max ratio", metrics={"classification": classification, "bestPeriodProfit": best_profit, "totalNetProfit": total_profit, "maxRatio": max_ratio})
    ratio = best_profit / total_profit if total_profit > 0 else None
    met = ratio is not None and ratio <= max_ratio
    return _runtime_decision(rule_id, rule_type, scope, allowed=True, action="OBJECTIVE_MET" if met else "TRACK_OBJECTIVE", reason="best-period ratio objective met" if met else "best-period ratio objective not met", metrics={"classification": classification, "objectiveMet": met, "bestPeriodProfit": best_profit, "totalNetProfit": total_profit, "ratio": ratio, "maxRatio": max_ratio, "numeratorPeriod": params.get("numeratorPeriod")})


def evaluate_minimum_active_periods(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    active = _first_context_float(context, "account.activePeriodCount", "account.activeSessionCount", "signal.activePeriodCount")
    minimum = coerce_float(params.get("minimum") if "minimum" in params else params.get("count"))
    classification = _classification(params)
    if active is None or minimum is None or minimum <= 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="minimum active periods requires active count and positive minimum", metrics={"classification": classification, "activePeriodCount": active, "minimum": minimum})
    met = active >= minimum
    return _runtime_decision(rule_id, rule_type, scope, allowed=True, action="OBJECTIVE_MET" if met else "TRACK_OBJECTIVE", reason="minimum active periods objective met" if met else "minimum active periods objective not met", metrics={"classification": classification, "objectiveMet": met, "activePeriodCount": active, "minimum": minimum, "period": params.get("period")})


def evaluate_position_limit(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any], *, default_quantity: float) -> dict[str, Any]:
    signal = context.get("signal") if isinstance(context.get("signal"), Mapping) else {}
    product = str(signal.get("product") or signal.get("symbol") or _path_get(context, "instrument.root") or "").strip().upper()
    quantity = order_quantity(signal, default_quantity=default_quantity)
    current = _first_context_float(context, "position.miniEquivalent", "account.currentMiniEquivalent") or 0.0
    multipliers = params.get("productMultipliers") if isinstance(params.get("productMultipliers"), Mapping) else {}
    product_root = extract_known_symbol_root(product, multipliers) or product
    multiplier = coerce_float(multipliers.get(product_root), coerce_float(params.get("defaultMultiplier")))
    maximum = coerce_float(params.get("maxMiniEquivalent"))
    classification = _classification(params)
    if multiplier is None or maximum is None or maximum <= 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="position limit requires a product multiplier and positive limit", metrics={"classification": classification, "product": product_root, "multiplier": multiplier, "maxMiniEquivalent": maximum})
    proposed = current + quantity * multiplier
    breached = proposed > maximum
    return _runtime_decision(rule_id, rule_type, scope, allowed=not breached, action="BLOCK_ORDER" if breached else "ALLOW", reason="position limit exceeded" if breached else "position limit passed", metrics={"classification": classification, "product": product_root, "quantity": quantity, "multiplier": multiplier, "currentMiniEquivalent": current, "proposedMiniEquivalent": proposed, "maxMiniEquivalent": maximum})


def evaluate_event_exposure_limit(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    exposure = _first_context_float(context, "account.eventExposure", "signal.eventExposure")
    maximum = coerce_float(params.get("maxExposure") if "maxExposure" in params else params.get("amount"))
    classification = _classification(params)
    if exposure is None or maximum is None or maximum < 0:
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="event exposure limit requires exposure and maximum", metrics={"classification": classification, "eventExposure": exposure, "maxExposure": maximum})
    breached = exposure > maximum
    return _runtime_decision(rule_id, rule_type, scope, allowed=not breached, action="BLOCK_ORDER" if breached else "ALLOW", reason="event exposure limit exceeded" if breached else "event exposure limit passed", metrics={"classification": classification, "eventExposure": exposure, "maxExposure": maximum, "event": _path_get(context, "event.name")})


def evaluate_payout_cycle_gate(rule_id: str, rule_type: str, scope: str, context: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    eligible = _path_get(context, "account.payoutEligible")
    if eligible is None:
        eligible = _path_get(context, "signal.payoutEligible")
    classification = _classification(params)
    if not isinstance(eligible, bool):
        return _not_evaluated_decision(rule_id, rule_type, scope, reason="payout cycle gate requires an eligibility state", metrics={"classification": classification, "payoutEligible": None, "cycle": params.get("window", "payout_cycle")})
    return _runtime_decision(rule_id, rule_type, scope, allowed=True, action="OBJECTIVE_MET" if eligible else "TRACK_OBJECTIVE", reason="payout cycle eligibility met" if eligible else "payout cycle eligibility not met", metrics={"classification": classification, "objectiveMet": eligible, "payoutEligible": eligible, "cycle": params.get("window", "payout_cycle")})


def evaluate_daily_trade_limit_rule(
    *, rule_id: str, rule_type: str, scope: str,
    signal: Mapping[str, Any], params: Mapping[str, Any], trade_count_by_day: Mapping[str, int],
    reserved_entry_count_by_day: Mapping[str, int] | None = None,
    timezone_name: str = "UTC", session_day: str | None = None,
) -> dict[str, Any]:
    from .filled_entry_budget import trading_day_key
    max_trades=coerce_float(params.get("maxTradesPerDay",params.get("max_trades_per_day",params.get("value"))),0.0) or 0.0
    day_key=trading_day_key(signal.get("timestamp"),timezone_name=timezone_name,session_day=session_day)
    used=trade_count_by_day.get(day_key,0) if day_key is not None else 0
    reserved=(reserved_entry_count_by_day or {}).get(day_key,0) if day_key is not None else 0
    missing=max_trades>0 and day_key is None
    filled_limit=max_trades>0 and used>=max_trades
    pending_limit=max_trades>0 and not filled_limit and used+reserved>=max_trades
    blocked=missing or filled_limit or pending_limit
    code=("DAILY_ENTRY_TIME_UNAVAILABLE" if missing else "DAILY_ENTRY_FILL_LIMIT" if filled_limit
          else "DAILY_ENTRY_CAPACITY_RESERVED" if pending_limit else "DAILY_ENTRY_FILL_ALLOWED")
    reason=("daily trade limit requires a valid signal timestamp" if missing
        else f"filled entry count {used:g} reached max {max_trades:g}" if filled_limit
        else f"entry capacity reserved: {used:g} filled + {reserved:g} pending, max {max_trades:g}" if pending_limit
        else "daily trade limit passed")
    return {"ruleId":rule_id,"type":rule_type,"scope":scope,"decision":"block" if blocked else "allow",
        "reason":reason,"reasonCode":code,"metrics":{"currentTradesForDay":used,"maxTradesPerDay":max_trades,
        "day":day_key,"reservedEntrySlots":reserved,"countBasis":"CONFIRMED_ENTRY_FILLS"}}


def evaluate_time_window_gate_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    allowed, metrics = time_window_allows(signal, params)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "allow" if allowed else "block",
        "reason": "signal timestamp is inside an allowed trading window" if allowed else "signal timestamp is outside allowed trading windows",
        "metrics": metrics,
    }


def evaluate_market_close_protection_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    state = market_close_protection_state(
        signal.get("timestamp"),
        params,
        symbol=str(signal.get("symbol") or "").strip().upper() or None,
    )
    metrics = dict(state.get("metrics") or {})
    if not state.get("evaluated"):
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block",
            "reason": str(state.get("reason") or "market close protection could not be evaluated"),
            "metrics": metrics,
        }
    if scope == "position":
        blocked = bool(state.get("forceCloseDue"))
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if blocked else "allow",
            "reason": "position must be flattened before market close" if blocked else "market close force-close window has not started",
            "metrics": metrics,
            "action": "flatten" if blocked else None,
        }
    blocked = bool(state.get("entryBlocked"))
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": "new entries are blocked before market close" if blocked else "market close no-entry window has not started",
        "metrics": metrics,
    }


def evaluate_loss_streak_gate_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    losses = first_float_param(signal, "lossStreak", "loss_streak", "consecutiveLosses", "consecutive_losses")
    max_losses = first_float_param(params, "maxLossStreak", "max_loss_streak", "maxConsecutiveLosses", "threshold", "value")
    require_input = coerce_bool(params.get("requireInput"), False)
    if losses is None or max_losses is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if require_input else "not_evaluated",
            "reason": "loss streak gate requires streak input that is unavailable" if require_input else "loss streak gate not evaluated: streak input or threshold unavailable",
            "metrics": {"lossStreak": losses, "maxLossStreak": max_losses, "requireInput": require_input},
        }
    blocked = losses >= max_losses
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"loss streak {losses:g} breaches max {max_losses:g}" if blocked else "loss streak gate passed",
        "metrics": {"lossStreak": losses, "maxLossStreak": max_losses},
    }


def evaluate_event_blackout_gate_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    timestamp = parse_dt(signal.get("timestamp"))
    active = coerce_bool(
        signal.get("eventBlackoutActive")
        or signal.get("event_blackout_active")
        or signal.get("blackoutActive")
        or signal.get("blackout_active"),
        False,
    )
    event_name = str(signal.get("eventName") or signal.get("event_name") or signal.get("blackoutEvent") or "").strip() or None
    windows = event_blackout_windows(params)
    matched_window: dict[str, Any] | None = None
    if timestamp is not None:
        for window in windows:
            start = parse_dt(window.get("start") or window.get("startTime"))
            end = parse_dt(window.get("end") or window.get("endTime"))
            if start is None or end is None:
                continue
            if start <= timestamp <= end:
                matched_window = {
                    "start": timestamp_iso(start),
                    "end": timestamp_iso(end),
                    "label": window.get("label") or window.get("name"),
                }
                break
    require_context = coerce_bool(params.get("requireContext"), False)
    has_explicit_state = any(
        key in signal
        for key in (
            "eventBlackoutActive",
            "event_blackout_active",
            "blackoutActive",
            "blackout_active",
        )
    )
    if not active and matched_window is None and not windows and not has_explicit_state:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if require_context else "not_evaluated",
            "reason": "event blackout requires context that is unavailable" if require_context else "event blackout not evaluated: no blackout context or windows",
            "metrics": {"eventBlackoutActive": None, "matchedWindow": None, "eventName": event_name, "requireContext": require_context},
        }
    blocked = active or matched_window is not None
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": "event blackout is active" if blocked else "event blackout gate passed",
        "metrics": {"eventBlackoutActive": active, "matchedWindow": matched_window, "eventName": event_name},
    }


def evaluate_cooldown_after_order_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    last_order_by_key: Mapping[str, datetime],
) -> dict[str, Any]:
    hit, metrics = recent_order_state_hit(signal, last_order_by_key, params, default_window_seconds=0.0)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if hit else "allow",
        "reason": "cooldown after order blocked signal" if hit else "cooldown after order passed",
        "metrics": metrics,
    }


def evaluate_entry_location_gate_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    default_quantity: float = 1.0,
) -> dict[str, Any] | None:
    price = first_float_param(signal, "entryPrice", "price", "close")
    reference = first_float_param(params, "referencePrice", "reference_price")
    reference_source = "params.referencePrice"
    if reference is None:
        for key in ("hma", "vwap", "ema", "sma", "referencePrice", "reference_price"):
            reference = first_float_param(signal, key)
            if reference is not None:
                reference_source = f"signal.{key}"
                break
    max_distance = first_float_param(
        params,
        "maxDistancePoints",
        "max_distance_points",
        "maxDistanceFromReference",
        "maxDistanceFromHma",
        "maxDistanceFromVWAP",
        "value",
    )
    degrade_distance = first_float_param(params, "degradeDistancePoints", "degrade_distance_points")
    if price is None or reference is None or max_distance is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "entry location not evaluated: price, reference, or max distance input unavailable",
            "metrics": {"price": price, "reference": reference, "maxDistancePoints": max_distance},
        }
    distance = abs(price - reference)
    quantity = order_quantity(signal, default_quantity=default_quantity)
    if distance > max_distance:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block",
            "reason": f"entry distance {distance:g} exceeds max {max_distance:g}",
            "metrics": {"price": price, "reference": reference, "referenceSource": reference_source, "distancePoints": distance, "maxDistancePoints": max_distance},
        }
    if degrade_distance is not None and distance > degrade_distance:
        multiplier = min(max(first_float_param(params, "degradePositionMultiplier", "degrade_position_multiplier") or 0.5, 0.0), 1.0)
        effective_quantity = max(quantity * multiplier, 0.0)
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "degrade",
            "reason": f"entry distance {distance:g} exceeds degrade threshold {degrade_distance:g}; quantity reduced",
            "metrics": {
                "price": price,
                "reference": reference,
                "referenceSource": reference_source,
                "distancePoints": distance,
                "degradeDistancePoints": degrade_distance,
                "maxDistancePoints": max_distance,
                "originalQuantity": quantity,
                "effectiveQuantity": effective_quantity,
            },
            "adjustment": {"effectiveQuantity": effective_quantity, "quantityMultiplier": multiplier},
        }
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "allow",
        "reason": "entry location passed",
        "metrics": {"price": price, "reference": reference, "referenceSource": reference_source, "distancePoints": distance, "maxDistancePoints": max_distance},
    }


def evaluate_market_data_freshness_gate_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    signal_time = parse_dt(signal.get("timestamp"))
    market_time = parse_dt(
        signal.get("marketDataTimestamp")
        or signal.get("market_data_timestamp")
        or signal.get("sourceTimestamp")
        or signal.get("barTimestamp")
        or signal.get("timestamp")
    )
    max_age = first_float_param(params, "maxAgeSeconds", "max_age_seconds", "value")
    require_timestamp = coerce_bool(params.get("requireTimestamp"), False)
    if signal_time is None or market_time is None:
        blocked = require_timestamp
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if blocked else "not_evaluated",
            "reason": "market data timestamp is required but unavailable" if blocked else "market data freshness not evaluated: missing timestamp input",
            "metrics": {"maxAgeSeconds": max_age, "requireTimestamp": require_timestamp},
        }
    age_seconds = max((signal_time - market_time).total_seconds(), 0.0)
    blocked = max_age is not None and age_seconds > max_age
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"market data age {age_seconds:g}s exceeds max {max_age:g}s" if blocked else "market data freshness passed",
        "metrics": {"ageSeconds": age_seconds, "maxAgeSeconds": max_age},
    }


def evaluate_regime_filter_gate_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    regime = str(signal.get("regime") or signal.get("marketRegime") or signal.get("trendRegime") or "").strip()
    allowed_regimes = string_set(params.get("allowedRegimes") or params.get("allowed_regimes"))
    blocked_regimes = string_set(params.get("blockedRegimes") or params.get("blocked_regimes"))
    if not regime:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "regime filter not evaluated: signal has no regime input",
            "metrics": {"allowedRegimes": sorted(allowed_regimes), "blockedRegimes": sorted(blocked_regimes)},
        }
    regime_key = regime.lower()
    blocked = regime_key in blocked_regimes or (bool(allowed_regimes) and regime_key not in allowed_regimes)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"regime '{regime}' is not allowed" if blocked else "regime filter passed",
        "metrics": {"regime": regime, "allowedRegimes": sorted(allowed_regimes), "blockedRegimes": sorted(blocked_regimes)},
    }


def evaluate_max_order_quantity_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    default_quantity: float,
) -> dict[str, Any]:
    quantity = order_quantity(signal, default_quantity=default_quantity)
    max_quantity = first_float_param(params, "maxQuantity", "max_quantity", "value")
    blocked = max_quantity is not None and quantity > max_quantity
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"order quantity {quantity:g} exceeds max {max_quantity:g}" if blocked else "max order quantity passed",
        "metrics": {"quantity": quantity, "maxQuantity": max_quantity},
    }


def evaluate_max_notional_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    default_quantity: float,
) -> dict[str, Any]:
    quantity = order_quantity(signal, default_quantity=default_quantity)
    entry_price = first_float_param(signal, "entryPrice", "price", "close")
    notional = abs(quantity * entry_price) if entry_price is not None else 0.0
    max_notional = first_float_param(params, "maxNotional", "max_notional", "value")
    missing_price = max_notional is not None and entry_price is None
    blocked = max_notional is not None and notional > max_notional
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked or missing_price else "allow",
        "reason": (
            f"order notional {notional:g} exceeds max {max_notional:g}"
            if blocked
            else "max notional could not be evaluated: missing entry price"
            if missing_price
            else "max notional passed"
        ),
        "metrics": {"quantity": quantity, "entryPrice": entry_price, "notional": notional, "maxNotional": max_notional},
    }


def evaluate_max_risk_per_trade_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    default_quantity: float,
    point_value_resolver: Callable[[str], float | None] | None = None,
    runtime_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    quantity = order_quantity(signal, default_quantity=default_quantity)
    max_risk = first_float_param(params, "maxRiskPerTrade", "max_risk_per_trade", "maxRisk", "value")
    budget_evidence = {}
    if params.get('riskBudgetScope') is not None:
        from .pretrade_risk import ExecutionAccountRiskSnapshot
        owner = (runtime_context or {}).get('executionAccountRiskSnapshot')
        try:
            if (params['riskBudgetScope'] != 'remaining_session_after_fees'
                    or not isinstance(owner, ExecutionAccountRiskSnapshot)
                    or max_risk is None or max_risk <= 0):
                raise ValueError('entry_session_risk_owner_unavailable')
            configured = max_risk
            max_risk, remaining = owner.available_price_risk(signal, max_risk)
            budget_evidence = {'configuredMaxRiskPerTrade': configured,
                'remainingSessionBudget': remaining, 'roundTripCommission': owner.round_trip_commission}
        except (ValueError, TypeError, OverflowError):
            return {'ruleId': rule_id, 'type': rule_type, 'scope': scope, 'decision': 'block',
                'reason': 'remaining session risk requires matching actual execution owner and fees',
                'metrics': {'riskBudgetScope': params['riskBudgetScope'], 'ownerAvailable': False}}
    estimated_risk = estimate_order_risk(
        signal,
        quantity=quantity,
        params=params,
        point_value_resolver=point_value_resolver,
    )
    blocked = max_risk is not None and estimated_risk is not None and estimated_risk > max_risk
    missing_inputs = max_risk is not None and estimated_risk is None
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked or missing_inputs else "allow",
        "reason": (
            f"estimated order risk {estimated_risk:g} exceeds max {max_risk:g}"
            if blocked
            else "max risk per trade could not be evaluated: missing stop distance inputs"
            if missing_inputs
            else "max risk per trade passed"
        ),
        "metrics": {"quantity": quantity, "estimatedRisk": estimated_risk, "maxRiskPerTrade": max_risk, **budget_evidence},
    }


def estimate_order_risk(
    signal: Mapping[str, Any],
    *,
    quantity: float,
    params: Mapping[str, Any],
    point_value_resolver: Callable[[str], float | None] | None = None,
) -> float | None:
    point_value = first_float_param(params, "pointValue", "point_value", "contractMultiplier")
    symbol = str(signal.get("symbol") or "")
    if point_value is None and point_value_resolver is not None:
        point_value = point_value_resolver(symbol)
    stop_distance = first_float_param(signal, "stopDistancePoints", "stop_distance_points", "stopPoints")
    if stop_distance is None:
        stop_distance = first_float_param(params, "stopDistancePoints", "stop_distance_points", "stopPoints")
    entry_price = coerce_float(signal.get("entryPrice") or signal.get("price") or signal.get("close"), 0.0) or 0.0
    stop_price = first_float_param(signal, "stopPrice", "stop_price")
    if stop_distance is None and stop_price is not None:
        stop_distance = abs(entry_price - stop_price)
    if stop_distance is None and "eeReferenceStop" in params:
        from .pretrade_risk import reference_stop_distance

        reference = params["eeReferenceStop"]
        if not isinstance(reference, Mapping):
            return None
        stop_distance = reference_stop_distance(signal, reference)
        if stop_distance is None:
            return None
    if stop_distance is None:
        atr = first_float_param(signal, "atr", "ATR")
        atr_multiple = first_float_param(signal, "atrMultiple", "atr_multiple")
        if atr_multiple is None:
            atr_multiple = first_float_param(params, "atrMultiple", "atr_multiple")
        if atr is not None and atr_multiple is not None:
            stop_distance = atr * atr_multiple
    if (stop_distance is None or point_value is None
            or not all(math.isfinite(value) for value in (stop_distance, point_value, quantity))
            or stop_distance <= 0 or point_value <= 0):
        return None
    estimated = abs(quantity) * stop_distance * point_value
    return estimated if math.isfinite(estimated) else None


def evaluate_duplicate_order_guard_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    last_order_by_key: Mapping[str, datetime],
) -> dict[str, Any]:
    duplicate, metrics = recent_order_state_hit(signal, last_order_by_key, params, default_window_seconds=0.0)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if duplicate else "allow",
        "reason": "duplicate order guard blocked repeated signal" if duplicate else "duplicate order guard passed",
        "metrics": metrics,
    }


def evaluate_slippage_guard_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    slippage_ticks = first_float_param(signal, "slippageTicks", "estimatedSlippageTicks", "estimated_slippage_ticks")
    max_slippage_ticks = first_float_param(params, "maxSlippageTicks", "max_slippage_ticks", "value")
    slippage_pct = first_float_param(signal, "slippagePct", "slippagePercent", "estimatedSlippagePct")
    max_slippage_pct = first_float_param(params, "maxSlippagePct", "max_slippage_pct", "maxSlippagePercent")
    require_estimate = coerce_bool(params.get("requireEstimate"), False)
    if max_slippage_ticks is None and max_slippage_pct is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "slippage guard not evaluated: max slippage threshold unavailable",
            "metrics": {"slippageTicks": slippage_ticks, "maxSlippageTicks": max_slippage_ticks, "slippagePct": slippage_pct, "maxSlippagePct": max_slippage_pct},
        }
    if slippage_ticks is None and slippage_pct is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if require_estimate else "not_evaluated",
            "reason": "slippage guard requires estimate that is unavailable" if require_estimate else "slippage guard not evaluated: slippage estimate unavailable",
            "metrics": {"slippageTicks": slippage_ticks, "maxSlippageTicks": max_slippage_ticks, "slippagePct": slippage_pct, "maxSlippagePct": max_slippage_pct, "requireEstimate": require_estimate},
        }
    tick_block = max_slippage_ticks is not None and slippage_ticks is not None and slippage_ticks > max_slippage_ticks
    pct_block = max_slippage_pct is not None and slippage_pct is not None and slippage_pct > max_slippage_pct
    blocked = tick_block or pct_block
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": "estimated slippage exceeds configured maximum" if blocked else "slippage guard passed",
        "metrics": {"slippageTicks": slippage_ticks, "maxSlippageTicks": max_slippage_ticks, "slippagePct": slippage_pct, "maxSlippagePct": max_slippage_pct},
    }


def evaluate_stale_quote_reject_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    timestamp = parse_dt(signal.get("timestamp"))
    quote_time = parse_dt(
        signal.get("quoteTimestamp")
        or signal.get("quote_timestamp")
        or signal.get("marketDataTimestamp")
        or signal.get("market_data_timestamp")
        or signal.get("sourceTimestamp")
    )
    age_seconds = first_float_param(signal, "quoteAgeSeconds", "quote_age_seconds", "marketDataAgeSeconds", "dataAgeSeconds")
    max_age_seconds = first_float_param(params, "rejectIfStaleQuoteSeconds", "maxQuoteAgeSeconds", "max_age_seconds", "maxAgeSeconds", "value")
    stale_quote_ms = first_float_param(params, "staleQuoteRejectMs", "stale_quote_reject_ms")
    if max_age_seconds is None and stale_quote_ms is not None:
        max_age_seconds = stale_quote_ms / 1000.0
    if age_seconds is None and timestamp is not None and quote_time is not None:
        age_seconds = max((timestamp - quote_time).total_seconds(), 0.0)
    require_quote = coerce_bool(params.get("requireQuoteTimestamp"), False)
    if age_seconds is None or max_age_seconds is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if require_quote else "not_evaluated",
            "reason": "stale quote reject requires quote timestamp that is unavailable" if require_quote else "stale quote reject not evaluated: quote age or threshold unavailable",
            "metrics": {"quoteAgeSeconds": age_seconds, "maxQuoteAgeSeconds": max_age_seconds, "requireQuoteTimestamp": require_quote},
        }
    blocked = age_seconds > max_age_seconds
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"quote age {age_seconds:g}s exceeds max {max_age_seconds:g}s" if blocked else "stale quote reject passed",
        "metrics": {"quoteAgeSeconds": age_seconds, "maxQuoteAgeSeconds": max_age_seconds},
    }


def evaluate_limit_price_band_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    limit_price = first_float_param(signal, "limitPrice", "limit_price", "orderLimitPrice")
    reference = first_float_param(params, "referencePrice", "reference_price")
    reference_source = "params.referencePrice"
    if reference is None:
        for key in ("lastPrice", "last", "mid", "mark", "bid", "ask", "price", "close"):
            reference = first_float_param(signal, key)
            if reference is not None:
                reference_source = f"signal.{key}"
                break
    max_distance = first_float_param(params, "maxDistancePoints", "max_distance_points", "maxPriceOffset", "value")
    max_ticks = first_float_param(params, "maxDistanceTicks", "max_distance_ticks", "maxTicks")
    tick_size = first_float_param(params, "tickSize", "tick_size")
    if max_distance is None and max_ticks is not None and tick_size is not None:
        max_distance = max_ticks * tick_size
    if limit_price is None or reference is None or max_distance is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "limit price band not evaluated: limit price, reference, or threshold unavailable",
            "metrics": {"limitPrice": limit_price, "referencePrice": reference, "referenceSource": reference_source, "maxDistancePoints": max_distance},
        }
    distance = abs(limit_price - reference)
    blocked = distance > max_distance
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"limit price distance {distance:g} exceeds max {max_distance:g}" if blocked else "limit price band passed",
        "metrics": {"limitPrice": limit_price, "referencePrice": reference, "referenceSource": reference_source, "distancePoints": distance, "maxDistancePoints": max_distance},
    }


def evaluate_daily_max_loss_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    pnl = first_float_param(signal, "dailyPnl", "daily_pnl", "accountDailyPnl", "realizedPnl")
    max_loss = first_float_param(params, "dailyMaxLoss", "maxDailyLoss", "daily_max_loss", "value")
    require_pnl = coerce_bool(params.get("requirePnl"), False)
    if pnl is None or max_loss is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block" if require_pnl else "not_evaluated",
            "reason": "daily max loss requires PnL input that is unavailable" if require_pnl else "daily max loss not evaluated: PnL input unavailable",
            "metrics": {"dailyPnl": pnl, "dailyMaxLoss": max_loss, "requirePnl": require_pnl},
        }
    blocked = pnl <= -abs(max_loss)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"daily PnL {pnl:g} breaches max loss {max_loss:g}" if blocked else "daily max loss passed",
        "metrics": {"dailyPnl": pnl, "dailyMaxLoss": max_loss},
    }


def evaluate_max_open_positions_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    positions_by_symbol: Mapping[str, float],
    symbols: Sequence[str] = (),
) -> dict[str, Any]:
    open_positions = sum(1 for quantity in positions_by_symbol.values() if abs(float(quantity)) > 0)
    symbol = str(signal.get("symbol") or (symbols[0] if symbols else "")).strip().upper()
    current_quantity = float(positions_by_symbol.get(symbol, 0.0))
    currently_open = abs(current_quantity) > 0
    side = str(signal.get("action") or signal.get("side") or "").strip().upper()
    is_reducing_existing = (
        currently_open
        and ((current_quantity > 0 and side in {"SELL", "SHORT"}) or (current_quantity < 0 and side in {"BUY", "LONG"}))
    )
    proposed_open = open_positions if currently_open else open_positions + 1
    max_open = first_float_param(params, "maxOpenPositions", "max_open_positions", "value")
    blocked = max_open is not None and not is_reducing_existing and (proposed_open > max_open or open_positions >= max_open)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"open positions {proposed_open:g} reached or exceeds max {max_open:g}" if blocked else "max open positions passed",
        "metrics": {
            "currentOpenPositions": open_positions,
            "proposedOpenPositions": proposed_open,
            "maxOpenPositions": max_open,
            "currentSymbolPosition": current_quantity,
            "isReducingExistingPosition": is_reducing_existing,
        },
    }


def evaluate_max_symbol_position_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    positions_by_symbol: Mapping[str, float],
    symbols: Sequence[str] = (),
    default_quantity: float = 1.0,
) -> dict[str, Any]:
    symbol = str(signal.get("symbol") or (symbols[0] if symbols else "")).strip().upper()
    current = abs(float(positions_by_symbol.get(symbol, 0.0)))
    quantity = order_quantity(signal, default_quantity=default_quantity)
    proposed = current + quantity
    max_position = first_float_param(params, "maxSymbolPosition", "max_symbol_position", "maxPosition", "value")
    blocked = max_position is not None and proposed > max_position
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"symbol position {proposed:g} exceeds max {max_position:g}" if blocked else "max symbol position passed",
        "metrics": {"currentPosition": current, "quantity": quantity, "proposedPosition": proposed, "maxSymbolPosition": max_position},
    }


def evaluate_reduce_on_risk_score_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
    default_quantity: float = 1.0,
) -> dict[str, Any]:
    risk_score = first_float_param(signal, "riskScore", "risk_score")
    degrade_threshold = first_float_param(params, "degradeThreshold", "degrade_threshold", "threshold")
    block_threshold = first_float_param(params, "blockThreshold", "block_threshold")
    if risk_score is None or (degrade_threshold is None and block_threshold is None):
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "reduce on risk score not evaluated: risk score or thresholds unavailable",
            "metrics": {"riskScore": risk_score, "degradeThreshold": degrade_threshold, "blockThreshold": block_threshold},
        }
    if block_threshold is not None and risk_score >= block_threshold:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "block",
            "reason": f"risk score {risk_score:g} breaches block threshold {block_threshold:g}",
            "metrics": {"riskScore": risk_score, "blockThreshold": block_threshold},
        }
    if degrade_threshold is not None and risk_score >= degrade_threshold:
        quantity = order_quantity(signal, default_quantity=default_quantity)
        multiplier = min(max(first_float_param(params, "degradePositionMultiplier", "degrade_position_multiplier") or 0.5, 0.0), 1.0)
        effective_quantity = max(quantity * multiplier, 0.0)
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "degrade",
            "reason": f"risk score {risk_score:g} breaches degrade threshold {degrade_threshold:g}; quantity reduced",
            "metrics": {
                "riskScore": risk_score,
                "degradeThreshold": degrade_threshold,
                "originalQuantity": quantity,
                "effectiveQuantity": effective_quantity,
            },
            "adjustment": {"effectiveQuantity": effective_quantity, "quantityMultiplier": multiplier},
        }
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "allow",
        "reason": "risk score reduction rule passed",
        "metrics": {"riskScore": risk_score, "degradeThreshold": degrade_threshold, "blockThreshold": block_threshold},
    }


def evaluate_max_unrealized_loss_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    unrealized_pnl = first_float_param(signal, "unrealizedPnl", "unrealized_pnl", "positionUnrealizedPnl", "openPnl")
    max_loss = first_float_param(params, "maxUnrealizedLoss", "max_unrealized_loss", "maxLoss", "value")
    if unrealized_pnl is None or max_loss is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "max unrealized loss not evaluated: unrealized PnL or threshold unavailable",
            "metrics": {"unrealizedPnl": unrealized_pnl, "maxUnrealizedLoss": max_loss},
        }
    blocked = unrealized_pnl <= -abs(max_loss)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"unrealized PnL {unrealized_pnl:g} breaches max loss {max_loss:g}" if blocked else "max unrealized loss passed",
        "metrics": {"unrealizedPnl": unrealized_pnl, "maxUnrealizedLoss": max_loss},
    }


def evaluate_max_position_age_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    timestamp = parse_dt(signal.get("timestamp") or signal.get("now"))
    opened_at = parse_dt(
        signal.get("positionOpenedAt")
        or signal.get("position_opened_at")
        or signal.get("entryTimestamp")
        or signal.get("entry_time")
    )
    current_age_seconds = first_float_param(signal, "positionAgeSeconds", "position_age_seconds", "holdingSeconds", "holding_seconds")
    max_age_seconds = first_float_param(params, "maxAgeSeconds", "max_age_seconds", "maxPositionAgeSeconds", "value")
    if max_age_seconds is None:
        max_age_minutes = first_float_param(params, "maxAgeMinutes", "max_age_minutes")
        if max_age_minutes is not None:
            max_age_seconds = max_age_minutes * 60.0
    if current_age_seconds is None and timestamp is not None and opened_at is not None:
        current_age_seconds = max((timestamp - opened_at).total_seconds(), 0.0)
    if current_age_seconds is None or max_age_seconds is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "max position age not evaluated: age input or threshold unavailable",
            "metrics": {"positionAgeSeconds": current_age_seconds, "maxAgeSeconds": max_age_seconds},
        }
    blocked = current_age_seconds >= max_age_seconds
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"position age {current_age_seconds:g}s reaches max {max_age_seconds:g}s" if blocked else "max position age passed",
        "metrics": {"positionAgeSeconds": current_age_seconds, "maxAgeSeconds": max_age_seconds},
    }


def evaluate_max_drawdown_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    drawdown = first_float_param(signal, "drawdown", "drawdownPct", "drawdown_pct", "maxDrawdown", "max_drawdown")
    max_drawdown = first_float_param(params, "maxDrawdown", "max_drawdown", "maxDrawdownPct", "max_drawdown_pct", "value")
    if drawdown is None or max_drawdown is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "max drawdown not evaluated: drawdown input or threshold unavailable",
            "metrics": {"drawdown": drawdown, "maxDrawdown": max_drawdown},
        }
    blocked = abs(drawdown) >= abs(max_drawdown)
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"drawdown {drawdown:g} breaches max {max_drawdown:g}" if blocked else "max drawdown passed",
        "metrics": {"drawdown": drawdown, "maxDrawdown": max_drawdown},
    }


def evaluate_max_margin_usage_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    margin_usage = first_float_param(signal, "marginUsage", "margin_usage", "marginUsagePct", "margin_usage_pct")
    max_margin_usage = first_float_param(params, "maxMarginUsage", "max_margin_usage", "maxMarginUsagePct", "max_margin_usage_pct", "value")
    if margin_usage is None or max_margin_usage is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "max margin usage not evaluated: margin input or threshold unavailable",
            "metrics": {"marginUsage": margin_usage, "maxMarginUsage": max_margin_usage},
        }
    blocked = margin_usage >= max_margin_usage
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"margin usage {margin_usage:g} breaches max {max_margin_usage:g}" if blocked else "max margin usage passed",
        "metrics": {"marginUsage": margin_usage, "maxMarginUsage": max_margin_usage},
    }


def evaluate_global_halt_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    active = coerce_bool(
        signal.get("globalHaltActive")
        or signal.get("global_halt_active")
        or signal.get("globalHalt")
        or signal.get("global_halt"),
        False,
    )
    until = timestamp_iso(signal.get("globalHaltUntil") or signal.get("global_halt_until"))
    if not active and until is None and not any(key in signal for key in ("globalHaltActive", "global_halt_active", "globalHalt", "global_halt")):
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "global halt not evaluated: halt state unavailable",
            "metrics": {"globalHaltActive": None, "globalHaltUntil": None},
        }
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if active else "allow",
        "reason": "global halt is active" if active else "global halt passed",
        "metrics": {"globalHaltActive": active, "globalHaltUntil": until},
    }


def evaluate_loss_streak_days_rule(
    *,
    rule_id: str,
    rule_type: str,
    scope: str,
    signal: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    days = first_float_param(signal, "lossStreakDays", "loss_streak_days", "consecutiveLossDays")
    max_days = first_float_param(params, "maxLossStreakDays", "max_loss_streak_days", "threshold", "value")
    if days is None or max_days is None:
        return {
            "ruleId": rule_id,
            "type": rule_type,
            "scope": scope,
            "decision": "not_evaluated",
            "reason": "loss streak days not evaluated: streak input or threshold unavailable",
            "metrics": {"lossStreakDays": days, "maxLossStreakDays": max_days},
        }
    blocked = days >= max_days
    return {
        "ruleId": rule_id,
        "type": rule_type,
        "scope": scope,
        "decision": "block" if blocked else "allow",
        "reason": f"loss streak days {days:g} breaches max {max_days:g}" if blocked else "loss streak days passed",
        "metrics": {"lossStreakDays": days, "maxLossStreakDays": max_days},
    }


def time_window_allows(signal: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    timestamp = parse_dt(signal.get("timestamp"))
    if timestamp is None:
        return False, {"reason": "missingTimestamp"}
    canonical_windows = params.get("windows")
    uses_canonical_utc_windows = (
        isinstance(canonical_windows, Sequence)
        and not isinstance(canonical_windows, (str, bytes, bytearray))
        and (
            not canonical_windows
            or any(isinstance(item, Mapping) and "startUtcStandard" in item for item in canonical_windows)
        )
    )
    if uses_canonical_utc_windows:
        timezone_name = str(params.get("timezone") or "America/New_York").strip()
        try:
            local_timestamp = timestamp.astimezone(ZoneInfo(timezone_name))
        except ZoneInfoNotFoundError:
            return False, {"reason": "invalidTimezone", "timezone": timezone_name}
        daylight = bool(local_timestamp.dst() and local_timestamp.dst() != timedelta(0))
        utc_timestamp = timestamp.astimezone(UTC)
        minutes = utc_timestamp.hour * 60 + utc_timestamp.minute
        window_metrics: list[str] = []
        for item in canonical_windows:
            if not isinstance(item, Mapping):
                continue
            start_key = "startUtcDaylight" if daylight else "startUtcStandard"
            end_key = "endUtcDaylight" if daylight else "endUtcStandard"
            start = str(item.get(start_key) or "").strip()
            end = str(item.get(end_key) or "").strip()
            parsed = parse_time_window(start, end)
            if parsed is None:
                continue
            start_minutes, end_minutes = parsed
            label = str(item.get("label") or item.get("windowId") or f"{start}-{end}")
            window_metrics.append(f"{label}:{start}-{end}Z")
            matched = (
                start_minutes <= minutes <= end_minutes
                if start_minutes <= end_minutes
                else minutes >= start_minutes or minutes <= end_minutes
            )
            if matched:
                return True, {
                    "timeUtc": utc_timestamp.time().isoformat(timespec="minutes"),
                    "timezone": timezone_name,
                    "daylightSaving": daylight,
                    "matchedWindow": label,
                }
        return False, {
            "timeUtc": utc_timestamp.time().isoformat(timespec="minutes"),
            "timezone": timezone_name,
            "daylightSaving": daylight,
            "windowsUtc": window_metrics,
        }
    windows = time_windows(params)
    if not windows:
        return True, {"time": timestamp.time().isoformat(timespec="minutes"), "windows": []}
    minutes = timestamp.hour * 60 + timestamp.minute
    for start_minutes, end_minutes, label in windows:
        if start_minutes <= end_minutes:
            matched = start_minutes <= minutes <= end_minutes
        else:
            matched = minutes >= start_minutes or minutes <= end_minutes
        if matched:
            return True, {"time": timestamp.time().isoformat(timespec="minutes"), "matchedWindow": label}
    return False, {"time": timestamp.time().isoformat(timespec="minutes"), "windows": [label for _, _, label in windows]}


def time_windows(params: Mapping[str, Any]) -> list[tuple[int, int, str]]:
    raw_windows = params.get("windows") or params.get("allowedWindows") or params.get("allowed_windows")
    windows: list[tuple[int, int, str]] = []
    if isinstance(raw_windows, Sequence) and not isinstance(raw_windows, (str, bytes)):
        for item in raw_windows:
            if not isinstance(item, Mapping):
                continue
            start = str(item.get("start") or item.get("startTime") or "").strip()
            end = str(item.get("end") or item.get("endTime") or "").strip()
            parsed = parse_time_window(start, end)
            if parsed is not None:
                windows.append((*parsed, f"{start}-{end}"))
    else:
        start = str(params.get("startTime") or params.get("start") or "").strip()
        end = str(params.get("endTime") or params.get("end") or "").strip()
        parsed = parse_time_window(start, end)
        if parsed is not None:
            windows.append((*parsed, f"{start}-{end}"))
    return windows


def event_blackout_windows(params: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_windows = params.get("windows") or params.get("blackoutWindows") or params.get("blackout_windows")
    if isinstance(raw_windows, Sequence) and not isinstance(raw_windows, (str, bytes, bytearray)):
        return [item for item in raw_windows if isinstance(item, Mapping)]
    start = params.get("start") or params.get("startTime")
    end = params.get("end") or params.get("endTime")
    if start is not None or end is not None:
        return [{"start": start, "end": end, "label": params.get("label") or params.get("name")}]
    return []


def parse_time_window(start: str, end: str) -> tuple[int, int] | None:
    def parse(value: str) -> int | None:
        if not value:
            return None
        parts = value.split(":")
        try:
            hour = int(parts[0])
            minute = int(parts[1]) if len(parts) > 1 else 0
        except (TypeError, ValueError):
            return None
        if hour < 0 or hour > 23 or minute < 0 or minute > 59:
            return None
        return hour * 60 + minute

    start_minutes = parse(start)
    end_minutes = parse(end)
    if start_minutes is None or end_minutes is None:
        return None
    return start_minutes, end_minutes


def recent_order_state_hit(
    signal: Mapping[str, Any],
    last_order_by_key: Mapping[str, datetime],
    params: Mapping[str, Any],
    *,
    default_window_seconds: float,
) -> tuple[bool, dict[str, Any]]:
    timestamp = parse_dt(signal.get("timestamp"))
    symbol = str(signal.get("symbol") or "").strip().upper()
    side = str(signal.get("action") or signal.get("side") or "").strip().upper()
    window_seconds = first_float_param(
        params,
        "windowSeconds",
        "window_seconds",
        "cooldownSeconds",
        "cooldown_seconds",
        "value",
    )
    if window_seconds is None:
        window_seconds = default_window_seconds
    key = f"{symbol}|{side}" if coerce_bool(params.get("sideAware"), True) else symbol
    last_timestamp = last_order_by_key.get(key) or last_order_by_key.get(symbol)
    if timestamp is None or last_timestamp is None:
        return False, {"key": key, "windowSeconds": window_seconds, "lastTimestamp": timestamp_iso(last_timestamp)}
    elapsed = max((timestamp - last_timestamp).total_seconds(), 0.0)
    hit = elapsed <= window_seconds
    return hit, {
        "key": key,
        "elapsedSeconds": elapsed,
        "windowSeconds": window_seconds,
        "lastTimestamp": timestamp_iso(last_timestamp),
    }


