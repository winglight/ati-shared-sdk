"""Opt-in structural entry validation using shared economics/pricing owners."""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Mapping


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def opening_range_prices(policy, refs, side):
    """Frozen range, opposite-edge stop, and optional exterior limit."""
    high, low = refs.get(policy.highReference), refs.get(policy.lowReference)
    if not _finite(high) or not _finite(low) or not _finite(high - low) or high <= low:
        raise ValueError("opening_range_protection_invalid_references")
    long = side == "LONG"
    width = high - low
    target = None
    if width < policy.targetBelowRangePoints:
        distance = width * policy.targetRangeMultiple
        target = high + distance if long else low - distance
        if not _finite(target):
            raise ValueError("opening_range_protection_invalid_target")
    return (low if long else high), target


def update_opening_range_atr(state, bar):
    from ati_shared_sdk.common.order_lifecycle import historical_bar_close_time

    timestamp = bar["timestamp"]
    if (timestamp.second or timestamp.microsecond
            or historical_bar_close_time(bar, "1m") != timestamp + timedelta(minutes=1)
            or any(bar.get(key) is False for key in ("closed", "confirmed", "is_closed", "isClosed"))):
        raise ValueError("opening_range_protection_requires_closed_bar")
    return state.update(timestamp, bar["high"], bar["low"], bar["close"])


def bind_closed_entry_signal(owner, signal, close, *, contract):
    from ati_shared_sdk.common.order_lifecycle import _next_open_clock

    if signal is None:
        return None
    if "_backtestCandidates" in signal:
        primary = {key: value for key, value in signal.items() if key != "_backtestCandidates"}
        return {**bind_closed_entry_signal(owner, primary, close, contract=contract), "_backtestCandidates": [
            bind_closed_entry_signal(owner, candidate, close, contract=contract)
            for candidate in signal["_backtestCandidates"]
        ]}
    if not owner._is_entry_signal(signal) or str(signal.get("orderType") or "MKT").upper() not in {"MKT", "MARKET"}:
        raise ValueError(f"{contract}_only_supports_market_entries_and_standing_protection")
    next_open, expected = _next_open_clock(signal, close)
    if next_open is not None and (next_open != "exact_next_open.v1" or expected != close.timestamp()):
        raise ValueError(f"{contract}_next_open_conflicts_with_decision_close")
    return {**signal, "timestamp": close.isoformat(), "metadata": {**(signal.get("metadata") or {}),
        "nextBarOpenContract": "exact_next_open.v1", "expectedNextBarOpenEpoch": close.timestamp()}}


def entry_geometry_rejection(owner, execution, pending, bar, ee_spec, *, symbol):
    """Check only frozen source levels and the executable open, before FILLED.

    No position, fee, fill counter, or execution-bar range is observed here.
    Absent strategyEntryGeometry never calls this opt-in historical path.
    """
    from ati_shared_sdk.common.order_lifecycle import _exact_next_open_epoch
    from ati_shared_sdk.common.pricing_defaults import normalize_stop_order_price
    from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
    from .prices import _on_grid, execution_price_increment

    def reject(reason, **trace):
        return {"reason": "strategy_entry_geometry_" + reason,
                "trace": {"priceBasis": "slipped_next_open", **trace}}

    declared_type = pending.signal.get("orderType")
    if (execution.fill_model.type != "next_bar_open" or pending.order_type != "MKT"
            or (declared_type is not None and str(declared_type).upper() not in {"MKT", "MARKET"})):
        return reject("requires_market_next_open")
    if _exact_next_open_epoch(pending.signal, pending.created_at) is None:
        return reject("requires_exact_next_open")
    if pending.symbol != str(symbol).strip().upper():
        return reject("conflicting_entry_symbol")
    actual_side = str(pending.signal.get("side") or pending.signal.get("action") or "").upper()
    if actual_side not in ({"BUY", "LONG"} if pending.side == "BUY" else {"SELL", "SHORT"}):
        return reject("conflicting_entry_side")
    raw_open = bar.get("open")
    if not _finite(raw_open):
        return reject("invalid_open")
    from ati_shared_sdk.common.strategy_execution import validate_strategy_entry_geometry_ee
    geometry = execution.strategyEntryGeometry
    try:
        stop_rule, target_rule = validate_strategy_entry_geometry_ee(ee_spec, geometry)
    except ValueError as exc:
        return {"reason": str(exc), "trace": {"priceBasis": "slipped_next_open"}}
    refs = pending.signal.get("referenceLevels")
    if not isinstance(refs, Mapping):
        return reject("missing_references")
    stop_reference = refs.get(stop_rule.params.get("reference") or "structureExtreme")
    if not _finite(stop_reference):
        return reject("invalid_references")
    side = "LONG" if pending.side == "BUY" else "SHORT"
    target_is_rr = target_rule is not None and resolve_ee_rule_semantic(target_rule.type, target_rule.params) == "take_profit.rr"
    if geometry.openingRangeProtection is not None:
        try:
            range_stop, target_reference = opening_range_prices(geometry.openingRangeProtection, refs, side)
        except ValueError:
            return reject("invalid_references")
        if stop_reference != range_stop:
            return reject("conflicting_stop_reference")
    else:
        target_reference = None if target_is_rr else refs.get(target_rule.params.get("reference"))
        if not target_is_rr and not _finite(target_reference):
            return reject("invalid_references")
    offset = stop_rule.params.get("offsetTicks", 0)
    tick = stop_rule.params.get("tickSize", 0)
    if (any(not _finite(v) or v < 0 for v in (offset, tick))
            or (offset > 0 and tick <= 0)):
        return reject("invalid_stop_offset")
    frozen_stop = float(stop_reference) + (-1 if side == "LONG" else 1) * float(offset) * float(tick)
    if not _finite(frozen_stop):
        return reject("invalid_stop_offset")
    # The ordinary binding owner must consume this same reference, not a
    # higher-priority effectiveStopPrice or a disabled reference rule.
    resolved_stop = owner._reference_stop_price_from_signal(pending.signal, ee_spec, side=side)
    risk = pending.signal.get("risk")
    overrides = [pending.signal.get("effectiveStopPrice")]
    if isinstance(risk, Mapping):
        overrides.append(risk.get("effectiveStopPrice"))
    if resolved_stop != frozen_stop or any(value is not None and
            (not _finite(value) or value != frozen_stop)
            for value in overrides):
        return reject("conflicting_stop_reference")
    stop = normalize_stop_order_price(frozen_stop, symbol=pending.symbol, side=side.lower())
    if frozen_stop == 0 or stop == 0:
        return reject("unusable_zero_stop")
    entry = owner._adverse_slippage_price(float(raw_open), execution,
                                        order_side=pending.side, symbol=pending.symbol)
    trace = {"rawOpen": raw_open, "entryPrice": entry, "stopPrice": stop}
    if geometry.openingRangeProtection is not None:
        direction = 1 if side == "LONG" else -1
        if not _finite(entry):
            return reject("invalid_prices", **trace)
        if any((price - bound) * direction <= 0 for price in (raw_open, entry) for bound in (stop, frozen_stop)):
            return reject("on_or_through_stop", **trace)
        if target_reference is not None:
            target = _on_grid(target_reference, execution_price_increment(pending.symbol), up=side == "LONG")
            if not _finite(target):
                return reject("invalid_prices", **trace)
            if any((bound - price) * direction <= 0 for price in (raw_open, entry) for bound in (target, target_reference)):
                return reject("on_or_through_target", **trace, targetPrice=target)
        return None
    if target_is_rr:
        if not all(_finite(v) for v in (entry, stop)):
            return reject("invalid_prices")
        # An executable slipped fill must not revive an entry invalid at the
        # observed open. Check the unrounded reference too: ordinary EE
        # binding rejects a fill on/through that level before seeding initialR.
        if ((min(raw_open, entry) <= max(stop, frozen_stop)) if side == "LONG"
                else (max(raw_open, entry) >= min(stop, frozen_stop))):
            return reject("on_or_through_stop", **trace)
        # The regular historical EE initializes its RR target from the actual
        # fill and normalized stop, then aligns its limit at the broker boundary.
        # No signal-supplied target or execution-bar high/low enters admission.
        rr = target_rule.params["rr"]
        target = entry + (entry - stop) * rr
        if not _finite(target):
            return reject("invalid_target_rr", **trace)
        order_target = _on_grid(target, execution_price_increment(pending.symbol), up=side == "LONG")
        if not _finite(order_target) or (order_target <= entry if side == "LONG" else order_target >= entry):
            return reject("invalid_target_rr", **trace)
        return None

    target = normalize_stop_order_price(target_reference, symbol=pending.symbol, side=side.lower())
    trace["targetPrice"] = target
    if not all(math.isfinite(v) for v in (entry, stop, target)):
        return reject("invalid_prices")
    if (entry <= stop if side == "LONG" else entry >= stop):
        return reject("on_or_through_stop", **trace)
    if (entry >= target if side == "LONG" else entry <= target):
        return reject("on_or_through_target", **trace)
    return None
