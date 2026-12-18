"""Shared historical execution economics, extracted from Cloud f4be918d.

This module owns the existing fill/risk/fee/position implementation. It never
imports a broker, Orders client, repository, worker pool or deployment service.
Consumers supply their validated session policy and state container; Cloud and
local historical consumers execute the same methods, including terminal closes.

Owner contract:
- ``_historical_policies.session_policy`` exposes entry_time/runtime_context
- ``_historical_policies.trading_timezone`` resolves daily risk buckets
- ``_coerce_timestamp`` preserves the consumer's existing timestamp ingress
- ``_historical_observer.rule_decision`` is optional diagnostic instrumentation
- ``_historical_trade_record_type`` may adapt the identical neutral round schema

The execution object retains the original validated execution-profile attributes
and model_dump contract. No implicit policy bypass is provided.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from math import isfinite
import math
from typing import Any, Literal, Mapping
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.ee_engine import (
    EEContext, EEPosition, EERiskState, estimate_ee_atr, extract_ee_atr_period,
    initialize_ee_entry_protection, reference_take_profit_price_from_signal, has_reference_take_profit, bind_ee_entry_references,
)
from ati_shared_sdk.common.execution_templates import (
    FEE_PROFILE_IBKR_DEFAULT_V1, FeeFill, calculate_fill_fees, resolve_fee_profile,
)
from ati_shared_sdk.common.order_lifecycle import PendingEntryOrder, historical_bar_close_time
from ati_shared_sdk.common.order_runner import ExecutionQuote, ExitExecutionIntent, build_exit_execution_plan
from ati_shared_sdk.common.pricing_defaults import extract_index_future_root, resolve_index_future_point_value
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from ati_shared_sdk.common.risk_runtime import (
    evaluate_runtime_risk_rule, historical_market_close_protection_exit,
    market_close_protection_state, order_quantity, utc_trade_day_key,
)
from ati_shared_sdk.common.runtime_parity import RuntimeParityShadowInputV1
from ati_shared_sdk.common.schemas import project_runtime_exit_order_intent
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec

from .prices import (
    HISTORICAL_EXECUTION_PRICE_VERSION, ProtectiveBarFill, adverse_slippage_price,
    execution_price_increment, protective_bar_fill,
)
from .state import _OpenPosition, _ReplaySession
from .quantities import executable_quantity

# Consumers retain their own request/state models, with this structural contract.
_RunState = Any
StudioBacktestRunCreateRequest = Any
StudioBacktestExecutionConfig = Any

IBKR_DEFAULT_FUTURES_COMMISSION = 0.85

IBKR_DEFAULT_MICRO_FUTURES_COMMISSION = 0.62

IBKR_DEFAULT_US_STOCK_PER_SHARE_COMMISSION = 0.005

IBKR_DEFAULT_US_STOCK_MIN_PER_ORDER = 1.0

IBKR_DEFAULT_US_STOCK_MAX_ORDER_PCT = 0.01

MICRO_FUTURES_ROOTS = {"MES", "MNQ", "MYM", "M2K"}


class HistoricalTradeFact(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    trade_id: str = Field(alias="tradeId")
    symbol: str
    side: Literal["LONG", "SHORT"]
    quantity: float
    entry_time: datetime = Field(alias="entryTime")
    entry_price: float = Field(alias="entryPrice")
    exit_time: datetime = Field(alias="exitTime")
    exit_price: float = Field(alias="exitPrice")
    pnl: float
    exit_reason: str = Field(alias="exitReason")
    holding_seconds: float = Field(alias="holdingSeconds")
    mae: float | None = None
    mfe: float | None = None
    ee_rule_id: str | None = Field(default=None, alias="eeRuleId")
    risk_trigger: dict[str, Any] | None = Field(default=None, alias="riskTrigger")
    initial_stop_risk: dict[str, Any] | None = Field(default=None, alias="initialStopRisk")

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
    quantity = executable_quantity(position.symbol, quantity)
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

def _frozen_hard_limits(execution: Any) -> Any:
    from .models import StudioBacktestExecutionConfig
    # Native execution may contain years of frozen session windows. Project
    # only the policy read here, preserving Pydantic's Python serialization
    # (including nested extra models). Re-read each call; do not cache mutable
    # limits or change the dump protocol of custom execution adapters.
    if (type(execution) is StudioBacktestExecutionConfig
            and getattr(execution.model_dump, "__func__", None) is BaseModel.model_dump):
        return execution.model_dump(mode="python", by_alias=True, include={"hardLimits"}).get("hardLimits")
    return execution.model_dump(mode="python", by_alias=True).get("hardLimits")


def frozen_entry_limit_reason(execution: Any, *, side: str, quantity: float, price: float,
                              point_value: float, equity: float | None = None,
                              gross_notional: float = 0.0, symbol_notional: float = 0.0) -> str | None:
    limits = _frozen_hard_limits(execution)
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
    limits = _frozen_hard_limits(execution)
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

VERSION = 'initial-stop-risk.v1'

def _positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0

def closed_lot_risk(position, point_value):
    # The SDK keeps these initial fields immutable as a trailing stop moves.
    # Do not substitute the final stop or reconstruct risk from realized loss.
    risk = getattr(getattr(position, 'ee_context', None), 'risk', None)
    stop = getattr(risk, 'initial_stop_price', None)
    points = getattr(risk, 'initial_risk_points', None)
    quantity = position.quantity
    known = _positive(points) and _positive(quantity) and _positive(point_value)
    return {'schemaVersion': VERSION, 'basis': 'CLOSED_LOT_QUANTITY',
            'state': 'OBSERVED' if known else 'UNKNOWN',
            'initialStopPrice': stop if type(stop) in (int, float) and isfinite(stop) else None,
            'initialRiskPoints': points if known else None,
            'initialRiskAmount': points * quantity * point_value if known else None}

def summarize_stop_risk(trades):
    observed = []
    for trade in trades:
        item = getattr(trade, 'initial_stop_risk', None)
        if (isinstance(item, dict) and item.get('schemaVersion') == VERSION
                and item.get('state') == 'OBSERVED'
                and _positive(item.get('initialRiskPoints'))
                and _positive(item.get('initialRiskAmount')) and _positive(trade.quantity)):
            observed.append((trade.quantity, item['initialRiskPoints'], item['initialRiskAmount']))
    count = len(observed)
    quantity = sum(row[0] for row in observed)
    return {'schemaVersion': VERSION, 'basis': 'CLOSED_LOT_QUANTITY',
            'state': 'COMPLETE' if count and count == len(trades) else 'PARTIAL' if count else 'UNKNOWN',
            'closedLots': len(trades), 'observedLots': count, 'unknownLots': len(trades) - count,
            'meanInitialRiskPoints': sum(q * p for q, p, _ in observed) / quantity if quantity else None,
            'meanInitialRiskAmount': sum(row[2] for row in observed) / count if count else None,
            'maxInitialRiskAmount': max((row[2] for row in observed), default=None),
            'interpretation': 'DESCRIPTIVE_NOT_PAIRED_ENTRIES_OR_PORTFOLIO_RISK',
            'includesGapSlippageAndFees': False}

class HistoricalEconomicsMixin:
    """Canonical historical economics shared by consumer owner adapters."""

    _historical_trade_record_type = HistoricalTradeFact

    @staticmethod
    def _account_risk_rule_id(
        risk_spec: Mapping[str, Any],
        rule_type: str,
        *,
        window: str | None = None,
    ) -> str:
        groups = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        rules = groups.get("account") if isinstance(groups.get("account"), list) else []
        for rule in rules:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            if str(rule.get("type") or "").strip() != rule_type:
                continue
            params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
            if window is not None and str(params.get("window") or "").strip() != window:
                continue
            return str(rule.get("ruleId") or rule_type)
        return f"{rule_type}.{window}" if window else rule_type

    @staticmethod
    def _market_close_protection_rule(risk_spec: Mapping[str, Any]) -> Mapping[str, Any] | None:
        rules = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        for scope in ("preEntry", "position"):
            items = rules.get(scope)
            if not isinstance(items, list):
                continue
            for rule in items:
                if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                    continue
                rule_type = str(rule.get("type") or rule.get("ruleType") or "").strip()
                if rule_type == "market_close_protection":
                    return rule
        return None

    @staticmethod
    def _evaluate_pending_order_risk(
        risk_spec: Mapping[str, Any],
        pending_order: PendingEntryOrder,
        bar: Mapping[str, Any],
        *,
        bar_index: int,
    ) -> list[Mapping[str, Any]]:
        rules = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        pending_rules = rules.get("pendingOrder") if isinstance(rules, Mapping) else None
        if not isinstance(pending_rules, list):
            return []
        decisions: list[Mapping[str, Any]] = []
        for rule in pending_rules:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            decision = evaluate_runtime_risk_rule(
                rule,
                scope="pendingOrder",
                signal=pending_order.signal,
                runtime_context={
                    "pendingOrder": pending_order.model_dump(by_alias=True, mode="json"),
                    "market": dict(bar),
                    "clock": {"barIndex": bar_index, "timestamp": bar.get("timestamp") or bar.get("end")},
                },
            )
            if decision is not None:
                decisions.append(decision)
        return decisions

    def _entry_risk_allows(
        self,
        risk_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        request: StudioBacktestRunCreateRequest,
        session: _ReplaySession,
        *,
        last_realized_loss_at: datetime | None = None,
        exit_engine_spec: Any = None,
        entry_atr: float | None = None,
        entry_cash: float | None = None,
        portfolio_positions: Any = None,
    ) -> bool:
        from ati_shared_sdk.common.pretrade_risk import bind_pretrade_risk_rule

        # Bind the same EE context as the live Risk adapter. The caller supplies
        # the completed signal bar's ATR, never a future fill bar observation.
        risk_signal = dict(signal)
        if entry_atr is not None:
            risk_signal["atr"] = entry_atr
        rules = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        symbol = str(signal.get("symbol") or request.symbols[0]).strip().upper()
        for scope in ("preEntry", "order", "position"):
            scope_rules = rules.get(scope)
            if not isinstance(scope_rules, list):
                continue
            for rule in scope_rules:
                if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                    continue
                if str(rule.get("type") or rule.get("ruleType") or "") in {"max_position_age", "max_unrealized_loss"}:
                    continue
                account_risk = None
                if (rule.get('params') or {}).get('riskBudgetScope') == 'remaining_session_after_fees':
                    from ati_shared_sdk.common.pretrade_risk import ExecutionAccountRiskSnapshot
                    quantity = abs(float(signal.get('quantity') or request.execution.default_quantity or 1.))
                    fee = self._round_trip_commission(request.execution, symbol, quantity,
                        entry_price=float(signal.get('close') or signal.get('price') or 0.))
                    try:
                        account_risk = ExecutionAccountRiskSnapshot.from_owner(session.account_rule_state,
                            symbol=symbol, timestamp=signal.get('timestamp'), cash=entry_cash,
                            round_trip_commission=fee)
                    except (ValueError, TypeError):
                        pass  # The shared rule fails closed when owner facts are unavailable.
                decision = evaluate_runtime_risk_rule(
                    bind_pretrade_risk_rule(rule, scope=scope, exit_engine_spec=exit_engine_spec),
                    scope=scope,
                    signal=risk_signal,
                    default_quantity=float(request.execution.default_quantity or 1.0),
                    symbols=request.symbols,
                    trade_count_by_day=session.risk_trade_count_by_day,
                    last_order_by_key=session.risk_last_order_by_key,
                    positions_by_symbol={symbol: sum(p.quantity * (1 if p.side == "LONG" else -1) for p in portfolio_positions)} if portfolio_positions is not None else {symbol: 0.0},
                    point_value_resolver=self._point_value,
                    runtime_context={
                        'executionAccountRiskSnapshot': account_risk,
                        **self._historical_policies.session_policy.runtime_context(request.execution, request.timeframe, symbol=symbol),
                        "clock": {"timestamp": signal.get("timestamp")},
                        "lifecycle": {"lastRealizedLossAt": last_realized_loss_at},
                        "tradingTimezone": self._historical_policies.trading_timezone(request.execution,symbol),
                        "reservedEntryCountsByDay": {
                            utc_trade_day_key(signal.get("timestamp")): session.filled_entry_budget.reserved_count()
                        },
                    },
                )
                observer = getattr(self, '_historical_observer', None)
                if observer is not None:
                    observer.rule_decision(rule, decision)
                if decision is not None and str(decision.get("decision") or "").lower() == "block":
                    from .event_trace import emit_trace, trace_source_key
                    emit_trace('RISK', timestamp=signal.get('timestamp'), source_key=trace_source_key(signal),
                        allowed=False, ruleId=rule.get('ruleId'), decision=decision)
                    return False
        from .event_trace import emit_trace, trace_source_key
        emit_trace('RISK', timestamp=signal.get('timestamp'), source_key=trace_source_key(signal), allowed=True)
        return True

    @staticmethod
    def _position_risk_exit_decision(
        risk_spec: Mapping[str, Any],
        *,
        position: _OpenPosition,
        bar: Mapping[str, Any],
        point_value: float,
        timeframe: str,
    ) -> Mapping[str, Any] | None:
        groups = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        rules = groups.get("position") if isinstance(groups.get("position"), list) else []
        timestamp = historical_bar_close_time(bar, timeframe)
        multiplier = 1.0 if position.side == "LONG" else -1.0
        unrealized_pnl = (
            (float(bar["close"]) - position.entry_price)
            * position.quantity
            * multiplier
            * point_value
        )
        signal = {
            "timestamp": timestamp,
            "symbol": position.symbol,
            "positionOpenedAt": position.entry_time,
            "positionAgeSeconds": max((timestamp - position.entry_time).total_seconds(), 0.0),
            "unrealizedPnl": unrealized_pnl,
        }
        for rule in rules:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            if str(rule.get("type") or rule.get("ruleType") or "") not in {"max_position_age", "max_unrealized_loss"}:
                continue
            decision = evaluate_runtime_risk_rule(rule, scope="position", signal=signal)
            if isinstance(decision, Mapping) and str(decision.get("decision") or "").lower() == "block":
                return decision
        return None

    def _record_entry_risk_state(
        self,
        signal: Mapping[str, Any],
        request: StudioBacktestRunCreateRequest,
        session: _ReplaySession,
    ) -> None:
        timestamp = self._coerce_timestamp(signal.get("timestamp"))
        symbol = str(signal.get("symbol") or request.symbols[0]).strip().upper()
        side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        # Submission retains spacing/cooldown state; only confirmed entry fills count.
        if timestamp is not None and symbol and side:
            session.risk_last_order_by_key[f"{symbol}|{side}"] = timestamp
            session.risk_last_order_by_key[symbol] = timestamp

    @staticmethod
    def _market_close_force_close_due(rule: Mapping[str, Any] | None, timestamp: Any, *, symbol: str | None = None) -> bool:
        if rule is None:
            return False
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        state = market_close_protection_state(timestamp, params, symbol=symbol)
        return bool(state.get("evaluated") and state.get("forceCloseDue"))

    @staticmethod
    def _historical_market_close_exit(
        rule: Mapping[str, Any] | None,
        bar: Mapping[str, Any],
        timeframe: str,
        *,
        symbol: str | None = None,
    ) -> dict[str, Any] | None:
        if rule is None:
            return None
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        return historical_market_close_protection_exit(
            bar,
            timeframe,
            params,
            symbol=symbol,
        )

    @staticmethod
    def _market_close_entry_blocked(rule: Mapping[str, Any] | None, timestamp: Any, *, symbol: str | None = None) -> bool:
        if rule is None:
            return False
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        state = market_close_protection_state(timestamp, params, symbol=symbol)
        return bool(state.get("evaluated") and state.get("entryBlocked"))

    def _apply_signal(
        self,
        *,
        state: _RunState,
        signal: Mapping[str, Any],
        bar: dict[str, Any],
        bar_index: int,
        fill_price: float,
        cash: float,
        position: _OpenPosition | None,
        ee_spec: ExitEngineSpec | None,
        ee_atr: float | None,
        point_value: float,
        portfolio_positions: Any = None,
    ) -> tuple[_OpenPosition | None, float]:
        intent = str(signal.get("intent") or signal.get("action") or "").upper()
        # Exit-like workflow signals are evaluated by EE before this entry
        # fill path. Never let this helper become a second, direct exit owner.
        if intent in {"CLOSE", "EXIT", "EXIT_LONG", "EXIT_SHORT"}:
            return position, cash
        side = str(signal.get("side") or signal.get("action") or "").upper()
        quantity = order_quantity(signal, default_quantity=float(state.request.execution.default_quantity or 1))
        if side in {"BUY", "LONG"}:
            normalized_side = "LONG"
        elif side in {"SELL", "SHORT"}:
            normalized_side = "SHORT"
        else:
            return position, cash
        if intent == "REVERSE" and position is not None:
            return position, cash
        if intent not in {"OPEN", "ENTRY", "BUY", "SELL", "REVERSE"}:
            return position, cash
        if frozen_short_entry_blocked(state.request.execution, {"side": normalized_side}):
            return position, cash
        if position is not None and not state.request.execution.allow_pyramiding:
            return position, cash
        raw_fill_price = float(fill_price)
        fill_price = self._adverse_slippage_price(
            raw_fill_price,
            state.request.execution,
            order_side="BUY" if normalized_side == "LONG" else "SELL",
            symbol=state.request.symbols[0],
        )
        reference_take_profit = has_reference_take_profit(ee_spec)
        entry_time = bar["timestamp"]
        entry_time = self._historical_policies.session_policy.entry_time(state.request.execution, entry_time, getattr(state.request, "timeframe", "1m"),
            at_close=state.request.execution.fill_model.type == "bar_close",
            symbol=str(signal.get("symbol") or state.request.symbols[0]))
        if entry_time is None:
            state.markers.append({"time": bar["timestamp"].isoformat(), "position": "aboveBar",
                "color": "#dc2626", "shape": "square", "text": "Entry blocked: session deadline"})
            return position, cash
        if (state.request.execution.fill_model.type == "bar_close" and (reference_take_profit
                or str(signal.get("orderType") or "MKT").upper() in {"MKT", "MARKET"})):
            entry_time = max(entry_time, self._bar_close_timestamp(bar, state.request.timeframe))
        held = portfolio_positions if portfolio_positions is not None else ([position] if position is not None else [])
        existing_notional = sum(abs(p.quantity * fill_price * point_value) for p in held)
        entry_equity = cash
        for held_position in held:
            entry_equity += (fill_price - held_position.entry_price) * held_position.quantity * point_value * (1 if held_position.side == "LONG" else -1)
        limit_reason = frozen_entry_limit_reason(state.request.execution, side=normalized_side,
            quantity=quantity, price=fill_price, point_value=point_value, equity=entry_equity,
            gross_notional=existing_notional, symbol_notional=existing_notional)
        if limit_reason:
            state.markers.append({"time": entry_time.isoformat(), "position": "aboveBar", "color": "#dc2626",
                                  "shape": "square", "text": f"Entry blocked: {limit_reason}", "price": fill_price})
            return position, cash
        if getattr(state.request.execution, "entryCapacitySpec", None) is not None and quantity != 1:
            raise ValueError("entry_capacity_requires_one_contract_signal")
        ee_context = None
        if ee_spec is not None:
            risk_snapshot = signal.get("risk") if isinstance(signal.get("risk"), Mapping) else {}
            effective_stop_price = self._coerce_optional_numeric_value(
                signal.get("effectiveStopPrice")
                or risk_snapshot.get("effectiveStopPrice")
            )
            if effective_stop_price is None:
                effective_stop_price = self._reference_stop_price_from_signal(
                    signal,
                    ee_spec,
                    side=normalized_side,
                )
            if not reference_take_profit and effective_stop_price is not None and not self._reference_stop_is_valid_for_entry(
                side=normalized_side,
                entry_price=fill_price,
                stop_price=effective_stop_price,
            ):
                return position, cash
            ee_context = EEContext(
                position=EEPosition(
                    symbol=state.request.symbols[0],
                    side="long" if normalized_side == "LONG" else "short",
                    quantity=quantity,
                    entryPrice=fill_price,
                    entryTime=entry_time.isoformat(),
                    ownerRouteKey=signal.get("routeKey"),
                    entryRouteEpisodeId=signal.get("routeEpisodeId"),
                ),
                risk=EERiskState(
                    effectiveStopPrice=effective_stop_price,
                    initialTakeProfitPrice=reference_take_profit_price_from_signal(signal, ee_spec),
                ),
            )
            if ee_spec.strategy_ee_spec is not None and any(
                rule.enabled and resolve_ee_rule_semantic(rule.type,rule.params)=='partial_take_profit.reference_price'
                for rule in ee_spec.strategy_ee_spec.layers.profit
            ):
                bind_ee_entry_references(ee_spec, ee_context, signal)
        state.markers.append(
            {
                "time": entry_time.isoformat(),
                "position": "belowBar" if normalized_side == "LONG" else "aboveBar",
                "color": "#16a34a" if normalized_side == "LONG" else "#dc2626",
                "shape": "arrowUp" if normalized_side == "LONG" else "arrowDown",
                "text": f"{normalized_side} entry",
                "price": fill_price,
            }
        )
        new_position = _OpenPosition(
            symbol=state.request.symbols[0],
            side=normalized_side,
            quantity=quantity,
            entry_time=entry_time,
            entry_price=fill_price,
            entry_raw_price=raw_fill_price,
            entry_slippage_points=abs(fill_price - raw_fill_price),
            ee_context=ee_context,
            entry_bar_index=bar_index,
            entry_order=self._backtest_shadow_entry_order(
                state.request,
                signal=signal,
                side="BUY" if normalized_side == "LONG" else "SELL",
                quantity=quantity,
                event_time=entry_time,
            ),
            owner_route_key=str(signal.get("routeKey") or "").strip() or None,
            entry_route_episode_id=str(signal.get("routeEpisodeId") or "").strip() or None,
            entry_producer_node_id=str(signal.get("producerNodeId") or "").strip() or None,
        )
        if reference_take_profit:
            new_position.entry_order["referenceTakeProfitProtection"] = True
        self._initialize_exit_targets(new_position, ee_spec, ee_atr)
        geometry = getattr(state.request.execution, "strategyEntryGeometry", None)
        if geometry is not None and geometry.openingRangeProtection is not None:
            from ati_shared_sdk.common.pricing_defaults import normalize_stop_order_price
            from .entry_geometry import opening_range_prices
            from .prices import _on_grid, execution_price_increment

            stop, target = opening_range_prices(geometry.openingRangeProtection,
                signal["referenceLevels"], normalized_side)
            new_position.stop_loss = normalize_stop_order_price(
                stop, symbol=new_position.symbol, side=normalized_side.lower())
            new_position.take_profit = _on_grid(target, execution_price_increment(new_position.symbol),
                up=normalized_side == "LONG") if target is not None else None
        sizing_reason = size_frozen_position(state.request.execution, new_position,
            equity=entry_equity, point_value=point_value)
        if sizing_reason:
            state.markers[-1]["text"] = f"Entry blocked: {sizing_reason}"
            return position, cash
        if getattr(state.request.execution, "entryCapacitySpec", None) is not None and new_position.quantity != 1:
            raise ValueError("entry_capacity_requires_one_contract_sizing")
        new_position.entry_order.update(filledEntryQuantity=new_position.quantity,
            timestamp=signal.get('timestamp'), sourceSignalKey=signal.get('sourceSignalKey'))
        return new_position, cash

    @staticmethod
    def _ee_exit_quantity(
        position_quantity: float,
        *,
        action: str,
        quantity: float | None,
        close_percent: float | None,
        symbol: str = "",
    ) -> float:
        position_quantity = executable_quantity(symbol, position_quantity)
        if action != "PARTIAL_EXIT":
            return position_quantity
        # Native SDK actions carry the total context quantity even for a
        # percentage reduction. The requested percentage is authoritative.
        if close_percent is not None and close_percent > 0:
            ratio = float(close_percent)
            if ratio > 1:
                ratio /= 100.0
            return executable_quantity(symbol, min(max(position_quantity * ratio, 0.0), position_quantity), reduction=True)
        if quantity is not None and quantity > 0:
            return executable_quantity(symbol, min(float(quantity), position_quantity), reduction=True)
        return position_quantity

    def _apply_exit_fill(
        self,
        *,
        state: _RunState,
        position: _OpenPosition,
        bar: dict[str, Any],
        fill_price: float,
        fill_quantity: float,
        cash: float,
        point_value: float,
        reason: str,
        ee_rule_id: str | None,
        order_runner_plan: Mapping[str, Any] | None = None,
        exit_time: datetime | None = None,
        exit_signal: Mapping[str, Any] | None = None,
    ) -> tuple[_OpenPosition | None, float]:
        position.quantity = executable_quantity(position.symbol, position.quantity)
        quantity = min(max(float(fill_quantity), 0.0), position.quantity)
        quantity = executable_quantity(position.symbol, quantity)
        if quantity <= 0:
            return position, cash
        closed_slice = replace(position, quantity=quantity)
        _, cash = self._close_position(
            state=state,
            position=closed_slice,
            bar=bar,
            price=fill_price,
            cash=cash,
            point_value=point_value,
            reason=reason,
            ee_rule_id=ee_rule_id,
            order_runner_plan=order_runner_plan,
            exit_time=exit_time,
            exit_signal=exit_signal,
        )
        remaining = position.quantity - quantity
        if remaining <= 1e-12:
            return None, cash
        position.quantity = remaining
        if position.ee_context is not None:
            position.ee_context.position.quantity = remaining
        return position, cash

    @staticmethod
    def _shadow_order_intents_by_strategy_id(
        request: StudioBacktestRunCreateRequest,
    ) -> dict[str, Any]:
        raw_shadow = request.unified_runtime_shadow
        if not isinstance(raw_shadow, Mapping):
            return {}
        try:
            parsed = RuntimeParityShadowInputV1.model_validate(raw_shadow)
        except Exception:
            return {}
        return {
            intent.strategy_intent_id: intent
            for intent in parsed.order_intents
        }

    @classmethod
    def _backtest_shadow_entry_order(
        cls,
        request: StudioBacktestRunCreateRequest,
        *,
        signal: Mapping[str, Any],
        side: str,
        quantity: float,
        event_time: datetime,
    ) -> dict[str, Any]:
        strategy_intent_id = str(signal.get("strategyIntentId") or "").strip()
        intent = cls._shadow_order_intents_by_strategy_id(request).get(
            strategy_intent_id
        )
        if (
            intent is None
            or intent.reduce_only
            or intent.side != side
            or Decimal(intent.quantity_decimal) != Decimal(str(quantity))
            or (
                signal.get("instrumentId")
                and str(signal.get("instrumentId")) != intent.instrument_id
            )
        ):
            return {}
        timestamp = event_time.isoformat()
        return {
            "eventId": f"backtest-order-event:{intent.command_id}",
            "intentId": intent.intent_id,
            "commandId": intent.command_id,
            "clientOrderId": intent.client_order_id,
            "strategyIntentId": intent.strategy_intent_id,
            "positionGroupId": intent.position_group_id,
            "instrumentId": intent.instrument_id,
            "executionTargetId": intent.execution_target_id,
            "timestamp": timestamp,
            "availableAt": timestamp,
        }

    @staticmethod
    def _reference_stop_is_valid_for_entry(*, side: str, entry_price: float, stop_price: float) -> bool:
        if side == "LONG":
            return stop_price < entry_price
        if side == "SHORT":
            return stop_price > entry_price
        return False

    @classmethod
    def _reference_stop_price_from_signal(
        cls,
        signal: Mapping[str, Any],
        ee_spec: ExitEngineSpec,
        *,
        side: str,
    ) -> float | None:
        references = signal.get("referenceLevels")
        if not isinstance(references, Mapping):
            return None
        strategy_spec = getattr(ee_spec, "strategy_ee_spec", None)
        layers = getattr(strategy_spec, "layers", None)
        risk_rules = getattr(layers, "risk", []) if layers is not None else []
        for rule in risk_rules or []:
            params = dict(getattr(rule, "params", {}) or {})
            if resolve_ee_rule_semantic(getattr(rule, "type", None), params) != "hard_stop.reference_price":
                continue
            reference_name = str(params.get("reference") or "structureExtreme")
            reference = cls._coerce_optional_numeric_value(references.get(reference_name))
            if reference is None:
                return None
            tick_size = cls._coerce_optional_numeric_value(params.get("tickSize")) or 0.0
            offset_ticks = cls._coerce_optional_numeric_value(params.get("offsetTicks")) or 0.0
            offset = tick_size * offset_ticks
            return reference - offset if side == "LONG" else reference + offset
        return None

    def _close_position(
        self,
        *,
        state: _RunState,
        position: _OpenPosition,
        bar: dict[str, Any],
        price: float,
        cash: float,
        point_value: float,
        reason: str,
        ee_rule_id: str | None,
        order_runner_plan: Mapping[str, Any] | None = None,
        exit_time: datetime | None = None,
        exit_signal: Mapping[str, Any] | None = None,
        protection_fill: ProtectiveBarFill | None = None,
    ) -> tuple[None, float]:
        position.quantity = executable_quantity(position.symbol, position.quantity)
        raw_exit_price = float(price)
        exit_order_side = "SELL" if position.side == "LONG" else "BUY"
        price = self._adverse_slippage_price(
            raw_exit_price,
            state.request.execution,
            order_side=exit_order_side,
            symbol=position.symbol,
            limit_price=protection_fill.limit_price if protection_fill else None,
        )
        exit_time = exit_time or bar["timestamp"]
        entry_exit = (getattr(position, "entry_order", None) or {}).get("entryProtectionExit", {})
        immediate_protection = (
            isinstance(entry_exit, Mapping) and entry_exit.get("reason") == reason
            and exit_time == position.entry_time
        )
        if (getattr(state.request.execution, 'sourceExecutionContract', None) is not None
                and reason in {'source_stop', 'source_target'}
                and bar['timestamp'] >= position.entry_time and exit_time == position.entry_time):
            immediate_protection = True
        if exit_time <= position.entry_time and not immediate_protection:
            exit_time = self._bar_close_timestamp(bar, state.request.timeframe)
        if exit_time <= position.entry_time and not immediate_protection:
            raise ValueError("Historical position exit must be later than its entry.")
        multiplier = 1 if position.side == "LONG" else -1
        gross_pnl = (price - position.entry_price) * position.quantity * multiplier * point_value
        entry_commission, exit_commission = self._backtest_fill_commissions(
            state.request.execution,
            position.symbol,
            position.quantity,
            entry_price=position.entry_price,
            exit_price=price,
        )
        original_quantity = float((getattr(position, 'entry_order', {}) or {}).get('filledEntryQuantity') or position.quantity)
        if original_quantity > position.quantity:
            original_entry_fee, _ = self._backtest_fill_commissions(state.request.execution,
                position.symbol, original_quantity, entry_price=position.entry_price, exit_price=price)
            entry_commission = original_entry_fee * position.quantity / original_quantity
        commission = entry_commission + exit_commission
        pnl = gross_pnl - commission
        resolved_order_runner_plan = (
            dict(order_runner_plan) if order_runner_plan is not None else None
        )
        if resolved_order_runner_plan is not None:
            resolved_order_runner_plan["preSlippageFilledPrice"] = raw_exit_price
            resolved_order_runner_plan["filledPrice"] = price
            resolved_order_runner_plan["executionSlippagePoints"] = abs(
                price - raw_exit_price
            )
        exit_order: dict[str, Any] = {}
        entry_order = getattr(position, "entry_order", {})
        if not isinstance(entry_order, Mapping):
            entry_order = {}
        shadow_intents = self._shadow_order_intents_by_strategy_id(state.request)
        explicit_exit_id = str((exit_signal or {}).get("strategyIntentId") or "").strip()
        explicit_exit = shadow_intents.get(explicit_exit_id)
        expected_exit_side = "SELL" if position.side == "LONG" else "BUY"
        if (
            explicit_exit is not None
            and explicit_exit.reduce_only
            and explicit_exit.side == expected_exit_side
            and Decimal(explicit_exit.quantity_decimal)
            == Decimal(str(position.quantity))
            and (
                not entry_order.get("instrumentId")
                or explicit_exit.instrument_id
                == entry_order.get("instrumentId")
            )
        ):
            timestamp = exit_time.isoformat()
            exit_order = {
                "eventId": f"backtest-order-event:{explicit_exit.command_id}",
                "intentId": explicit_exit.intent_id,
                "commandId": explicit_exit.command_id,
                "clientOrderId": explicit_exit.client_order_id,
                "strategyIntentId": explicit_exit.strategy_intent_id,
                "positionGroupId": explicit_exit.position_group_id,
                "instrumentId": explicit_exit.instrument_id,
                "executionTargetId": explicit_exit.execution_target_id,
                "timestamp": timestamp,
                "availableAt": timestamp,
            }
        elif exit_signal is None and entry_order:
            entry_intent = shadow_intents.get(
                str(entry_order.get("strategyIntentId") or "").strip()
            )
            if entry_intent is not None:
                if reason == "flatten_at_end":
                    trigger_type = "simulation_boundary"
                    trigger_id = "end-of-window"
                elif ee_rule_id in {"stop_loss", "take_profit"}:
                    trigger_type = "protective_order"
                    trigger_id = str(ee_rule_id)
                else:
                    trigger_type = "exit_engine"
                    trigger_id = f"{ee_rule_id or reason}:EXIT_POSITION"
                generated_exit = project_runtime_exit_order_intent(
                    entry_intent,
                    quantity=Decimal(str(position.quantity)),
                    trigger_type=trigger_type,
                    trigger_id=trigger_id,
                    event_time=exit_time,
                )
                timestamp = generated_exit.available_at
                exit_order = {
                    "eventId": f"backtest-order-event:{generated_exit.command_id}",
                    "intentId": generated_exit.intent_id,
                    "commandId": generated_exit.command_id,
                    "clientOrderId": generated_exit.client_order_id,
                    "strategyIntentId": generated_exit.strategy_intent_id,
                    "positionGroupId": generated_exit.position_group_id,
                    "instrumentId": generated_exit.instrument_id,
                    "executionTargetId": generated_exit.execution_target_id,
                    "timestamp": timestamp,
                    "availableAt": timestamp,
                    "orderIntent": generated_exit.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                }
        shadow_trade_evidence = (
            {
                "entryCommission": entry_commission,
                "exitCommission": exit_commission,
                "entryOrder": dict(entry_order),
                "exitOrder": exit_order,
            }
            if state.request.unified_runtime_shadow is not None
            else {}
        )
        if getattr(state.request.execution, "entryCapacitySpec", None) is not None:
            # Opt-in portfolios need the real lot/order binding on every native
            # consumer's trade row, including ordinary Backtest reports. Keep
            # the default single-entry serialization unchanged.
            shadow_trade_evidence.setdefault("entryOrder", dict(entry_order))
        trade = self._historical_trade_record_type(
            tradeId=f"trade_{len(state.trades) + 1:04d}",
            symbol=position.symbol,
            side=position.side,
            quantity=position.quantity,
            pointValue=point_value,
            entryTime=position.entry_time,
            entryPrice=position.entry_price,
            exitTime=exit_time,
            exitPrice=price,
            pnl=pnl,
            exitReason=reason,
            holdingSeconds=max((exit_time - position.entry_time).total_seconds(), 0.0),
            mae=position.mae,
            mfe=position.mfe,
            eeRuleId=ee_rule_id,
            grossPnl=gross_pnl,
            commission=commission,
            initialStopRisk=closed_lot_risk(position, point_value),
            slippageEvidence={
                "model": state.request.execution.slippage_model.type,
                "ticksPerFill": state.request.execution.slippage_model.ticks,
                "tickSize": state.request.execution.slippage_model.tick_size,
                "entryRawPrice": getattr(position, "entry_raw_price", None)
                or position.entry_price,
                "entryPriceImpact": float(
                    getattr(position, "entry_slippage_points", 0.0) or 0.0
                ),
                "exitRawPrice": raw_exit_price,
                "exitPriceImpact": abs(price - raw_exit_price),
                "executionPriceVersion": HISTORICAL_EXECUTION_PRICE_VERSION,
                **({"theoreticalTriggerPrice": protection_fill.theoretical_price,
                    "executableOrderPrice": protection_fill.order_price,
                    "orderType": "LMT" if protection_fill.limit_price is not None else "STP",
                    "priceIncrement": protection_fill.price_increment}
                   if protection_fill else {}),
            },
            orderRunnerPlan=resolved_order_runner_plan,
            **shadow_trade_evidence,
        )
        from .causal_entry_observation import observe_native_trade
        observe_native_trade(position, trade)
        state.trades.append(trade)
        from .event_trace import emit_trace
        emit_trace('EE' if ee_rule_id else 'EXIT', timestamp=exit_time,
            source_key=position.entry_order.get('sourceSignalKey'),
            orderId=position.entry_order.get('nativeOrderId'), tradeId=trade.trade_id,
            ruleId=ee_rule_id, reason=reason, quantity=position.quantity, price=price,
            grossPnl=gross_pnl, commission=commission, netPnl=pnl)
        state.markers.append(
            {
                "time": exit_time.isoformat(),
                "position": "aboveBar" if position.side == "LONG" else "belowBar",
                "color": "#2563eb",
                "shape": "arrowDown" if position.side == "LONG" else "arrowUp",
                "text": f"exit {pnl:.2f}",
                "price": price,
                "tradeId": trade.trade_id,
            }
        )
        prepaid = 0.0
        if getattr(state.request.execution, 'sourceExecutionContract', None) is not None:
            prepaid = position.entry_order.get('sourceEntryCommissionPaid')
            if prepaid != entry_commission:
                raise ValueError('source_execution_entry_commission_checkpoint_mismatch')
        return None, cash + pnl + prepaid

    @classmethod
    def _bar_close_timestamp(cls, bar: Mapping[str, Any], timeframe: str) -> datetime:
        return historical_bar_close_time(bar, timeframe)

    def _backtest_fill_commissions(
        self,
        execution: StudioBacktestExecutionConfig,
        symbol: str,
        quantity: float,
        *,
        entry_price: float | None = None,
        exit_price: float | None = None,
    ) -> tuple[float, float]:
        """Return the authoritative fee applied to each Backtest fill."""

        if quantity <= 0:
            return 0.0, 0.0
        if execution.commission_per_contract is not None:
            one_side = abs(quantity) * max(
                float(execution.commission_per_contract),
                0.0,
            )
            return one_side, one_side
        if execution.fee_profile_id:
            profile = resolve_fee_profile(execution.fee_profile_id)
            product = str(symbol).strip().upper()
            asset_class = (
                "FUT" if resolve_index_future_point_value(symbol) is not None else "STK"
            )
            entry = calculate_fill_fees(
                profile,
                FeeFill(
                    product=product,
                    assetClass=asset_class,
                    side="buy",
                    quantity=abs(quantity),
                    price=(
                        entry_price
                        if entry_price is not None and entry_price > 0
                        else 1
                    ),
                ),
            )
            exit_fill = calculate_fill_fees(
                profile,
                FeeFill(
                    product=product,
                    assetClass=asset_class,
                    side="sell",
                    quantity=abs(quantity),
                    price=(
                        exit_price
                        if exit_price is not None and exit_price > 0
                        else 1
                    ),
                ),
            )
            return float(entry.total), float(exit_fill.total)
        commission_kind, rate = self._commission_rate(execution, symbol)
        if rate <= 0:
            return 0.0, 0.0
        if commission_kind == "per_share":
            shares = abs(quantity)
            return (
                self._stock_order_commission(shares, rate, entry_price),
                self._stock_order_commission(shares, rate, exit_price),
            )
        one_side = abs(quantity) * rate
        return one_side, one_side

    def _round_trip_commission(
        self,
        execution: StudioBacktestExecutionConfig,
        symbol: str,
        quantity: float,
        *,
        entry_price: float | None = None,
        exit_price: float | None = None,
    ) -> float:
        entry, exit_fill = self._backtest_fill_commissions(
            execution,
            symbol,
            quantity,
            entry_price=entry_price,
            exit_price=exit_price,
        )
        return entry + exit_fill

    @staticmethod
    def _commission_rate(execution: StudioBacktestExecutionConfig, symbol: str) -> tuple[str, float]:
        if execution.commission_per_contract is not None:
            return "per_contract", max(float(execution.commission_per_contract), 0.0)
        model = str(execution.commission_model or "none").strip().lower()
        if model in {"", "none", "zero", "no_commission"}:
            return "per_contract", 0.0
        if model in {"ibkr_default", "ibkr", "interactive_brokers"}:
            if resolve_index_future_point_value(symbol) is not None:
                # Model-only execution predates versioned profiles and must
                # replay with legacy v1 economics. New defaults select v2
                # explicitly; never silently reprice a frozen no-profile run.
                root = extract_index_future_root(symbol)
                if root not in FEE_PROFILE_IBKR_DEFAULT_V1.components[0].product_rates:
                    # Preserve legacy model-only pricing for other index futures.
                    return "per_contract", IBKR_DEFAULT_FUTURES_COMMISSION
                charge = calculate_fill_fees(FEE_PROFILE_IBKR_DEFAULT_V1, FeeFill(
                    product=symbol, assetClass="FUT", side="buy", quantity=1, price=1,
                ))
                return "per_contract", float(charge.total)
            return "per_share", IBKR_DEFAULT_US_STOCK_PER_SHARE_COMMISSION
        if model.startswith("fixed:"):
            try:
                return "per_contract", max(float(model.split(":", 1)[1]), 0.0)
            except (TypeError, ValueError):
                return "per_contract", 0.0
        return "per_contract", 0.0

    @staticmethod
    def _stock_round_trip_commission(
        *,
        quantity: float,
        per_share: float,
        entry_price: float | None,
        exit_price: float | None,
    ) -> float:
        shares = abs(quantity)
        if shares <= 0 or per_share <= 0:
            return 0.0
        return HistoricalEconomicsMixin._stock_order_commission(shares, per_share, entry_price) + HistoricalEconomicsMixin._stock_order_commission(
            shares,
            per_share,
            exit_price,
        )

    @staticmethod
    def _stock_order_commission(quantity: float, per_share: float, fill_price: float | None) -> float:
        base = quantity * per_share
        commission = max(base, IBKR_DEFAULT_US_STOCK_MIN_PER_ORDER)
        if fill_price is None or fill_price <= 0:
            return commission
        return min(commission, quantity * fill_price * IBKR_DEFAULT_US_STOCK_MAX_ORDER_PCT)

    def _close_if_stop_or_target_hit(
        self,
        *,
        state: _RunState,
        position: _OpenPosition,
        bar: dict[str, Any],
        cash: float,
        point_value: float,
        at_open: bool = False,
    ) -> tuple[_OpenPosition | None, float]:
        entry_exit = (getattr(position, "entry_order", None) or {}).get("entryProtectionExit")
        if isinstance(entry_exit, Mapping):
            # Protection starts at the actual slipped fill, not at the earlier
            # execution bar open or any pre-entry excursion. Keep both fills.
            return self._close_position(
                state=state, position=position, bar=bar, price=position.entry_price,
                cash=cash, point_value=point_value, reason=entry_exit["reason"],
                ee_rule_id=entry_exit.get("ruleId"), exit_time=position.entry_time,
            )
        if (getattr(position, "entry_order", None) or {}).get("referenceTakeProfitProtection") and position.entry_time >= self._bar_close_timestamp(bar, state.request.timeframe):
            return position, cash
        if position.stop_loss is None and position.take_profit is None:
            return position, cash
        open_price = float(bar.get("open") or 0.0)
        fill = protective_bar_fill(
            symbol=position.symbol, side=position.side,
            stop_loss=position.stop_loss, take_profit=position.take_profit,
            open_price=open_price,
            high=open_price if at_open else float(bar.get("high") or 0.0),
            low=open_price if at_open else float(bar.get("low") or 0.0),
        )
        if fill is None:
            return position, cash
        return self._close_position(
            state=state, position=position, bar=bar, price=fill.price,
            cash=cash, point_value=point_value, reason=fill.reason,
            ee_rule_id=fill.reason, protection_fill=fill,
            exit_time=bar["timestamp"] if at_open else self._bar_close_timestamp(bar, state.request.timeframe),
        )

    def _initialize_exit_targets(
        self,
        position: _OpenPosition,
        ee_spec: ExitEngineSpec | None,
        ee_atr: float | None,
    ) -> None:
        if ee_spec is None or ee_spec.strategy_ee_spec is None or position.ee_context is None:
            return
        targets = initialize_ee_entry_protection(
            ee_spec,
            position.ee_context,
            atr=ee_atr,
            timestamp=position.entry_time.isoformat(),
            timeframe=ee_spec.strategy_ee_spec.runtime.timeframe,
        )
        position.stop_loss = targets["stopLoss"]
        position.take_profit = targets["takeProfit"]
        decision = targets.get("entryDecision")
        if decision is not None and decision.action.type == "EXIT_POSITION":
            position.entry_order["entryProtectionExit"] = {
                "reason": decision.action.reason, "ruleId": decision.source.rule_id,
            }

    @staticmethod
    def _point_value(symbol: str) -> float:
        from .instrument_context import frozen_instrument_value
        frozen = frozen_instrument_value(symbol, "pointValue")
        if frozen is not None:
            return float(frozen)
        return float(resolve_index_future_point_value(symbol) or 1.0)

    def _estimate_atr(self, bars: list[dict[str, Any]], index: int, ee_spec: ExitEngineSpec) -> float | None:
        return estimate_ee_atr(bars, index, ee_spec)

    def _extract_atr_period(self, ee_spec: ExitEngineSpec) -> int:
        return extract_ee_atr_period(ee_spec)

    @staticmethod
    def _coerce_numeric_value(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _coerce_optional_numeric_value(value: Any) -> float | None:
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _adverse_slippage_price(
        price: float,
        execution: StudioBacktestExecutionConfig,
        *,
        order_side: str,
        symbol: str | None = None,
        limit_price: float | None = None,
    ) -> float:
        return adverse_slippage_price(
            price, order_side=order_side,
            ticks=execution.slippage_model.ticks,
            tick_size=execution.slippage_model.tick_size,
            price_increment=(execution_price_increment(symbol)
                             if symbol and execution.slippage_model.ticks else None),
            limit_price=limit_price,
        )

    def _order_runner_exit_plan(
        self,
        *,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        quantity: float,
        price: float,
        attempt: int = 1,
        market_fallback_approved: bool = False,
    ) -> dict[str, Any] | None:
        exit_protection = order_spec.get("exitProtection")
        if not isinstance(exit_protection, Mapping) or not bool(exit_protection.get("enabled")):
            return None
        target_stop_price = self._coerce_optional_numeric_value(
            signal.get("targetStopPrice")
            or signal.get("target_stop_price")
            or signal.get("stopPrice")
            or signal.get("stop_price")
        )
        if target_stop_price is None:
            return None
        raw_side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        if raw_side not in {"BUY", "SELL"}:
            return None
        position_side = str(signal.get("positionSide") or signal.get("position_side") or "").strip().upper()
        if position_side not in {"LONG", "SHORT"}:
            position_side = "LONG" if raw_side == "SELL" else "SHORT"
        intent = ExitExecutionIntent.model_validate(
            {
                "intentId": str(signal.get("signalId") or signal.get("id") or f"bt-exit-{uuid4().hex[:16]}"),
                "symbol": str(signal.get("symbol") or ""),
                "side": raw_side,
                "quantity": quantity,
                "positionSide": position_side,
                "targetStopPrice": target_stop_price,
                "triggerPrice": self._coerce_numeric_value(signal.get("triggerPrice") or signal.get("trigger_price"), price),
                "reason": str(signal.get("reason") or "backtest_exit_protection"),
                "decisionTraceId": str(signal.get("decisionTraceId") or signal.get("decision_trace_id") or ""),
                "orderSpecId": str(order_spec.get("orderSpecId") or order_spec.get("id") or ""),
            }
        )
        quote = ExecutionQuote.model_validate(
            {
                "symbol": intent.symbol,
                "last": price,
                "bid": self._coerce_optional_numeric_value(signal.get("bid") or signal.get("bestBid") or signal.get("best_bid")),
                "ask": self._coerce_optional_numeric_value(signal.get("ask") or signal.get("bestAsk") or signal.get("best_ask")),
            }
        )
        plan = build_exit_execution_plan(
            order_spec=order_spec,
            intent=intent,
            quote=quote,
            runtime_adapter="backtest",
            attempt=attempt,
            market_fallback_approved=market_fallback_approved,
        )
        action = plan.actions[0] if plan.actions else None
        return {
            "schemaVersion": plan.schema_version,
            "planId": plan.plan_id,
            "intentId": plan.intent_id,
            "orderSpecId": plan.order_spec_id,
            "runtimeAdapter": plan.runtime_adapter,
            "status": plan.status,
            "reason": plan.reason,
            "orderType": action.order_type if action is not None else None,
            "limitPrice": action.limit_price if action is not None else None,
            "targetStopPrice": plan.target_stop_price,
            "preExitPrice": plan.pre_exit_price,
            "triggerPrice": plan.trigger_price,
            "tickSize": plan.tick_size,
            "attempt": plan.attempt,
            "trace": plan.trace,
            "actions": [item.model_dump(by_alias=True) for item in plan.actions],
        }

    def _resolve_order_runner_backtest_fill(
        self,
        *,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        quantity: float,
        price: float,
        bar: Mapping[str, Any],
    ) -> tuple[float | None, dict[str, Any] | None]:
        first_plan = self._order_runner_exit_plan(
            order_spec=order_spec,
            signal=signal,
            quantity=quantity,
            price=price,
            attempt=1,
        )
        if first_plan is None:
            return None, None
        max_attempts = self._order_runner_max_attempts(order_spec)
        last_plan = first_plan
        for attempt in range(1, max_attempts + 1):
            plan = first_plan if attempt == 1 else self._order_runner_exit_plan(
                order_spec=order_spec,
                signal=signal,
                quantity=quantity,
                price=price,
                attempt=attempt,
            )
            if plan is None:
                return None, None
            last_plan = plan
            if plan.get("status") != "planned":
                return None, self._enrich_order_runner_backtest_plan(plan, filled=False, attempts=attempt)
            order_type = str(plan.get("orderType") or "").upper()
            if order_type == "MKT":
                return price, self._enrich_order_runner_backtest_plan(
                    plan,
                    filled=True,
                    attempts=attempt,
                    filled_price=price,
                    fallback_used=bool(plan.get("reason") == "market_fallback_exit"),
                )
            limit_price = self._coerce_optional_numeric_value(plan.get("limitPrice"))
            if order_type == "LMT" and limit_price is not None and self._order_runner_limit_fills(plan, bar, limit_price):
                return limit_price, self._enrich_order_runner_backtest_plan(
                    plan,
                    filled=True,
                    attempts=attempt,
                    filled_price=limit_price,
                )
        fallback_plan = self._order_runner_exit_plan(
            order_spec=order_spec,
            signal=signal,
            quantity=quantity,
            price=price,
            attempt=max_attempts + 1,
            market_fallback_approved=False,
        )
        if fallback_plan is None:
            return None, self._enrich_order_runner_backtest_plan(last_plan, filled=False, attempts=max_attempts)
        if fallback_plan.get("status") == "planned" and str(fallback_plan.get("orderType") or "").upper() == "MKT":
            return price, self._enrich_order_runner_backtest_plan(
                fallback_plan,
                filled=True,
                attempts=max_attempts + 1,
                filled_price=price,
                fallback_used=True,
            )
        return None, self._enrich_order_runner_backtest_plan(fallback_plan, filled=False, attempts=max_attempts)

    @staticmethod
    def _order_runner_max_attempts(order_spec: Mapping[str, Any]) -> int:
        exit_protection = order_spec.get("exitProtection")
        execution = exit_protection.get("execution") if isinstance(exit_protection, Mapping) else None
        retry = execution.get("retry") if isinstance(execution, Mapping) else None
        try:
            retry_config = retry if isinstance(retry, Mapping) else {}
            parsed = int(retry_config.get("maxAttempts") or retry_config.get("max_attempts") or 1)
        except (TypeError, ValueError):
            parsed = 1
        return max(parsed, 1)

    @staticmethod
    def _order_runner_limit_fills(plan: Mapping[str, Any], bar: Mapping[str, Any], limit_price: float) -> bool:
        high = HistoricalEconomicsMixin._coerce_optional_numeric_value(bar.get("high")) or limit_price
        low = HistoricalEconomicsMixin._coerce_optional_numeric_value(bar.get("low")) or limit_price
        if high < low:
            high, low = low, high
        actions = plan.get("actions")
        action = actions[0] if isinstance(actions, list) and actions and isinstance(actions[0], Mapping) else {}
        side = str(action.get("side") or "").strip().upper()
        if side == "SELL":
            return high >= limit_price
        if side == "BUY":
            return low <= limit_price
        return low <= limit_price <= high

    @staticmethod
    def _enrich_order_runner_backtest_plan(
        plan: Mapping[str, Any],
        *,
        filled: bool,
        attempts: int,
        filled_price: float | None = None,
        fallback_used: bool = False,
    ) -> dict[str, Any]:
        enriched = dict(plan)
        target = HistoricalEconomicsMixin._coerce_optional_numeric_value(enriched.get("targetStopPrice"))
        tick_size = HistoricalEconomicsMixin._coerce_optional_numeric_value(enriched.get("tickSize"))
        limit_price = HistoricalEconomicsMixin._coerce_optional_numeric_value(enriched.get("limitPrice"))
        enriched.update(
            {
                "filled": filled,
                "attempts": attempts,
                "plannedLimitPrice": limit_price,
                "filledPrice": filled_price,
                "fallbackUsed": fallback_used,
            }
        )
        if target is not None and filled_price is not None and tick_size and tick_size > 0:
            enriched["realizedSlippageTicks"] = round(abs(filled_price - target) / tick_size, 6)
        return enriched

    def _update_excursion(self, position: _OpenPosition, price: float) -> None:
        favorable = price - position.entry_price if position.side == "LONG" else position.entry_price - price
        adverse = -favorable
        position.mfe = max(position.mfe, favorable)
        position.mae = max(position.mae, adverse)


