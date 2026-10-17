"""Bind frozen research execution limits to the existing runtime risk engine."""
from __future__ import annotations

from copy import deepcopy
import math
from typing import Any, Mapping


def frozen_entry_quantities(execution: Any, signal: Any) -> Any:
    """Apply the approved fixed sizing before Risk and pending-order creation."""
    policy = getattr(execution, 'researchQuantity', None)
    if not isinstance(policy, Mapping) or policy.get('mode') != 'FIXED' or not isinstance(signal, Mapping):
        return signal
    quantity = policy.get('fixed')
    if type(quantity) not in (int, float) or not math.isfinite(quantity) or quantity <= 0:
        raise ValueError('Frozen fixed quantity must be finite and positive')
    result = dict(signal)
    candidates = signal.get('_backtestCandidates')
    if isinstance(candidates, list):
        result['_backtestCandidates'] = [frozen_entry_quantities(execution, row) for row in candidates]
    intent = str(signal.get('intent') or signal.get('action') or '').upper()
    action = str(signal.get('action') or signal.get('side') or '').upper()
    if intent in {'CLOSE', 'EXIT', 'EXIT_LONG', 'EXIT_SHORT', 'REDUCE', 'REDUCE_ONLY'} or action in {
        'CLOSE', 'EXIT', 'EXIT_LONG', 'EXIT_SHORT', 'CLOSE_LONG', 'CLOSE_SHORT'}:
        return result
    if action in {'BUY', 'SELL', 'LONG', 'SHORT', 'OPEN', 'ENTRY', 'REVERSE'}:
        result['quantity'] = float(quantity)
    return result


def frozen_risk_quantity(execution: Any, *, quantity: float, side: str, price: float,
                         stop_price: float | None, point_value: float, equity: float) -> tuple[float, str | None]:
    policy = getattr(execution, 'researchQuantity', None)
    if isinstance(policy, Mapping) and policy.get('mode') == 'FIXED':
        fixed = policy.get('fixed')
        if type(fixed) not in (int, float) or not math.isfinite(fixed) or fixed <= 0:
            raise ValueError('Frozen fixed quantity must be finite and positive')
        return float(fixed), None
    if isinstance(policy, Mapping) and policy.get("mode") == "AUTO_ASSET":
        if not math.isfinite(price) or price <= 0:
            return 0, "invalid_auto_sizing_price"
        if policy.get("assetClass") == "future":
            return float(policy["futureUnits"]), None
        if policy.get("assetClass") not in {"equity", "etf"}:
            raise ValueError("unsupported automatic sizing asset class")
        return float(policy["cheapEquityUnits"] if price < float(policy["cheapPriceThreshold"]) else policy["equityUnits"]), None
    if not isinstance(policy, Mapping) or policy.get("mode") != "RISK_FRACTION":
        return quantity, None
    from ati_shared_sdk.common.risk_runtime import evaluate_risk_budget_position_sizing
    fraction = float(policy["riskFraction"])
    if not math.isfinite(fraction) or not 0 < fraction <= 1:
        raise ValueError("invalid frozen risk fraction")
    distance = None if stop_price is None else (price - stop_price) * (1 if side.upper() in {"BUY", "LONG"} else -1)
    if any(not math.isfinite(value) for value in (price, point_value, equity)) or (distance is not None and not math.isfinite(distance)):
        return 0, "invalid_risk_sizing_evidence"
    decision = evaluate_risk_budget_position_sizing("research.frozen.risk_fraction", "risk_budget_position_sizing", "order",
        {"account": {"equity": equity}, "risk": {"riskDistance": distance}, "instrument": {"pointValue": point_value}},
        {"riskPct": fraction})
    if decision["decision"] != "allow":
        return 0, str(decision["reason"])
    return float(decision["metrics"]["effectiveQuantity"]), None


def size_frozen_position(execution: Any, position: Any, *, equity: float, point_value: float) -> str | None:
    quantity, reason = frozen_risk_quantity(execution, quantity=position.quantity, side=position.side,
        price=position.entry_price, stop_price=position.stop_loss, point_value=point_value, equity=equity)
    if reason:
        return reason
    reason = frozen_entry_limit_reason(execution, side=position.side, quantity=quantity,
        price=position.entry_price, point_value=point_value, equity=equity)
    if reason:
        return reason
    position.quantity = quantity
    if position.ee_context is not None:
        position.ee_context.position.quantity = quantity
    if isinstance(position.entry_order, dict):
        position.entry_order["quantity"] = quantity
    return None


def frozen_entry_limit_reason(execution: Any, *, side: str, quantity: float, price: float,
                              point_value: float, equity: float | None = None,
                              gross_notional: float = 0.0, symbol_notional: float = 0.0) -> str | None:
    limits = execution.model_dump(mode="python", by_alias=True).get("hardLimits")
    if not isinstance(limits, Mapping):
        return None
    if frozen_short_entry_blocked(execution, {"side": side}):
        return "short_entries_prohibited"
    if not any(limits.get(key) is not None for key in ("maxGrossLeverage", "maxPositionFraction")):
        return None
    # Signal-discovery passes have no account ledger. They may check side,
    # but must leave numerical limits to the fill pass with actual equity.
    if equity is None:
        return None
    capital = float(equity)
    values = (capital, quantity, price, point_value, gross_notional, symbol_notional)
    if (not all(math.isfinite(value) for value in values) or min(capital, quantity, price, point_value) <= 0
            or min(gross_notional, symbol_notional) < 0):
        return "invalid_entry_exposure_evidence"
    proposed = abs(quantity * price * point_value)
    for key, existing in (("maxGrossLeverage", gross_notional), ("maxPositionFraction", symbol_notional)):
        if limits.get(key) is None:
            continue
        fraction = float(limits[key])
        if not math.isfinite(fraction) or fraction <= 0:
            raise ValueError(f"invalid frozen {key}")
        if existing + proposed > capital * fraction:
            return f"{key}_exceeded"
    return None


def frozen_short_entry_blocked(execution: Any, signal: Mapping[str, Any]) -> bool:
    """The execution-level short restriction never blocks a reducing exit."""
    limits = execution.model_dump(mode="python", by_alias=True).get("hardLimits")
    if not isinstance(limits, Mapping) or limits.get("allowShort") is not False:
        return False
    intent = str(signal.get("intent") or "").upper()
    action = str(signal.get("action") or signal.get("side") or "").upper()
    if intent in {"CLOSE", "EXIT", "EXIT_LONG", "EXIT_SHORT", "REDUCE", "REDUCE_ONLY"} or action in {
        "CLOSE", "EXIT", "EXIT_LONG", "EXIT_SHORT", "CLOSE_LONG", "CLOSE_SHORT",
    }:
        return False
    return action in {"SELL", "SHORT"}


def apply_frozen_account_limits(spec: Mapping[str, Any], execution: Any) -> dict[str, Any]:
    raw = execution.model_dump(mode="python", by_alias=True)
    limits = raw.get("hardLimits")
    if not isinstance(limits, Mapping) or limits.get("maxDailyLossFraction") is None:
        return dict(spec)
    fraction = float(limits["maxDailyLossFraction"])
    capital = float(execution.initial_cash)
    if not math.isfinite(fraction) or not 0 < fraction <= 1 or not math.isfinite(capital) or capital <= 0:
        raise ValueError("frozen daily loss limit requires positive capital and a fraction in (0, 1]")
    maximum = fraction * capital
    result = deepcopy(dict(spec))
    groups = result.setdefault("rules", {})
    # The shared account engine consumes the first trading-session loss
    # rule. Fold all enabled limits into the strictest one before binding.
    matching = []
    for rows in groups.values():
        for rule in rows:
            params = rule.get("params") or {}
            if (rule.get("enabled") is not False and rule.get("type") == "period_loss_limit"
                    and params.get("window") == "trading_session"):
                value = params.get("amount")
                if value is not None:
                    value = float(value)
                    if not math.isfinite(value) or value <= 0:
                        raise ValueError("existing daily loss limit has invalid amount")
                    maximum = min(maximum, value)
                matching.append(rule)
    for rule in matching:
        rule["params"]["amount"] = maximum
    groups.setdefault("account", []).insert(0, {
        "ruleId": "research.frozen.daily_loss", "type": "period_loss_limit", "enabled": True,
        "params": {"window": "trading_session", "amount": maximum,
                   "action": "flatten_and_lock_session"},
    })
    result.update(schemaVersion="effective-risk-runtime.v3", enabled=True)
    return result

