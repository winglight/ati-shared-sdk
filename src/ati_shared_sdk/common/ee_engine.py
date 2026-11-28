"""Layered Exit Engine V2 evaluator for offline/simulation use."""

from __future__ import annotations

from datetime import UTC, datetime, time, timezone
from decimal import Decimal
import math
from typing import Annotated, Any, Literal, Mapping, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.pricing_defaults import normalize_stop_order_price, resolve_min_price_increment
from ati_shared_sdk.common.exit_protection import (
    MainProtectionPlan,
    MainProtectionState,
    ProtectionBar,
    advance_main_protection,
)
from ati_shared_sdk.common.risk_ee_spec import (
    require_executable_ee_rule,
    resolve_ee_rule_semantic,
)
from ati_shared_sdk.common.schemas.strategy_spec import EERuleSpec, ExitEngineSpec

SUPPORTED_EE_RULE_SEMANTICS: frozenset[str] = frozenset(
    {
        "hard_stop.fixed_points",
        "hard_stop.percent",
        "hard_stop.atr_multiple",
        "hard_stop.reference_price",
        "max_unrealized_loss.points",
        "time_stop.not_profitable",
        "time_stop.mfe_below_rr",
        "time_stop.max_holding",
        "session_close.flatten",
        "stale_data.freeze_or_exit",
        "take_profit.rr",
        "take_profit.percent",
        "take_profit.fixed_points",
        "take_profit.atr_multiple",
        "take_profit.reference_price",
        "partial_take_profit.reference_price",
        "partial_take_profit.rr_ladder",
        "break_even.after_rr",
        "trailing_stop.atr",
        "protection.staged",
        "profit_giveback.percent",
        "reverse_signal.reduce_then_close",
        "trend_invalidation.close_confirmed",
        "emergency_exit.engine_or_order_error",
        "emergency_exit.account_risk_intent",
    }
)


def _finite_float(value: Any, *, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    return parsed if math.isfinite(parsed) else float(default)


class EEPosition(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    symbol: str
    side: Literal["long", "short"]
    quantity: float = Field(gt=0)
    entry_price: float = Field(alias="entryPrice")
    current_price: float | None = Field(default=None, alias="currentPrice")
    entry_time: str | None = Field(default=None, alias="entryTime")
    owner_route_key: str | None = Field(default=None, alias="ownerRouteKey")
    entry_route_episode_id: str | None = Field(default=None, alias="entryRouteEpisodeId")


class EERiskState(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    initial_atr: float | None = Field(default=None, alias="initialAtr", gt=0, allow_inf_nan=False)
    initial_stop_price: float | None = Field(default=None, alias="initialStopPrice")
    initial_risk_points: float | None = Field(default=None, alias="initialRiskPoints")
    current_stop_price: float | None = Field(default=None, alias="currentStopPrice")
    current_stop_rule_id: str | None = Field(default=None, alias="currentStopRuleId")
    current_take_profit_price: float | None = Field(default=None, alias="currentTakeProfitPrice")
    manual_take_profit_price: float | None = Field(default=None, alias="manualTakeProfitPrice")
    initial_take_profit_price: float | None = Field(default=None, alias="initialTakeProfitPrice", allow_inf_nan=False, strict=True, frozen=True)
    effective_stop_price: float | None = Field(default=None, alias="effectiveStopPrice")
    reference_trailing_points: dict[str, Annotated[float, Field(gt=0, allow_inf_nan=False)]] = Field(
        default_factory=dict, alias="referenceTrailingPoints",
    )
    trailing_price_timestamp: str | None = Field(default=None, alias="trailingPriceTimestamp")
    current_rr: float = Field(default=0.0, alias="currentRR")
    unrealized_pnl_points: float = Field(default=0.0, alias="unrealizedPnLPoints")


class EEStateMetrics(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holding_bars: int = Field(default=0, alias="holdingBars", ge=0)
    holding_seconds: int = Field(default=0, alias="holdingSeconds", ge=0)
    mfe_points: float = Field(default=0.0, alias="mfePoints")
    mae_points: float = Field(default=0.0, alias="maePoints")
    high_watermark: float | None = Field(default=None, alias="highWatermark")
    low_watermark: float | None = Field(default=None, alias="lowWatermark")


class EEContext(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    context_id: str = Field(default_factory=lambda: f"ee-pos-{uuid4().hex[:12]}", alias="contextId")
    ee_id: str | None = Field(default=None, alias="eeId")
    state: Literal["NEW", "ACTIVE", "PROTECTED", "TRAILING", "EXIT_PENDING", "CLOSED", "FROZEN", "ERROR"] = "NEW"
    position: EEPosition
    risk: EERiskState = Field(default_factory=EERiskState)
    state_metrics: EEStateMetrics = Field(default_factory=EEStateMetrics, alias="stateMetrics")
    triggered_rules: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="triggeredRules")
    orders: dict[str, Any] = Field(default_factory=dict)
    protection_states: dict[str, MainProtectionState] = Field(default_factory=dict, alias="protectionStates")
    account_risk_exit_intent: bool = Field(
        default=False, alias="accountRiskExitIntent"
    )


class EEMarketSnapshot(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    price: float
    open: float | None = None
    high: float | None = None
    low: float | None = None
    timestamp: str | None = None
    timeframe: str | None = None
    atr: float | None = None
    volume: float | None = None
    average_volume: float | None = Field(default=None, alias="averageVolume")
    bar_index: int | None = Field(default=None, alias="barIndex")
    is_bar_close: bool = Field(default=False, alias="isBarClose")
    confirmed_timeframes: list[str] = Field(default_factory=list, alias="confirmedTimeframes")
    data_age_seconds: float | None = Field(default=None, alias="dataAgeSeconds")
    signal_action: Literal["BUY", "SELL", "HOLD"] | None = Field(default=None, alias="signalAction")
    signal_side: Literal["long", "short"] | None = Field(default=None, alias="signalSide")
    signal_route_key: str | None = Field(default=None, alias="signalRouteKey")
    signal_route_episode_id: str | None = Field(default=None, alias="signalRouteEpisodeId")


def ee_signal_context_from_action(action: Any = None, side: Any = None) -> tuple[Literal["BUY", "SELL", "HOLD"] | None, Literal["long", "short"] | None]:
    action_text = str(action or "").strip().upper()
    side_text = str(side or "").strip().lower()
    # EXIT_* describes the position being closed, while Reverse Signal needs
    # the opposing signal side.  Action is authoritative because older
    # producers may still attach side="long" to EXIT_LONG (and vice versa).
    if action_text in {"EXIT_LONG", "CLOSE_LONG"}:
        return "SELL", "short"
    if action_text in {"EXIT_SHORT", "CLOSE_SHORT"}:
        return "BUY", "long"
    if action_text in {"BUY", "LONG"} or side_text in {"buy", "long"}:
        return "BUY", "long"
    if action_text in {"SELL", "SHORT"} or side_text in {"sell", "short"}:
        return "SELL", "short"
    if action_text == "HOLD":
        return "HOLD", None
    return None, None


def ee_completed_bar_fields(bar: Mapping[str, Any]) -> dict[str, float | None]:
    """Carry actual OHLC into every replay path without inventing missing bars."""
    result: dict[str, float | None] = {}
    for name in ("open", "high", "low", "volume", "averageVolume"):
        raw = bar.get(name)
        if raw is None:
            result[name] = None
            continue
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError(f"EE completed bar {name} must be finite")
        result[name] = value
    return result


def extract_ee_atr_period(ee_spec: ExitEngineSpec) -> int:
    strategy_spec = ee_spec.strategy_ee_spec
    if strategy_spec is None:
        return 14
    for rule in [*strategy_spec.layers.risk, *strategy_spec.layers.profit, *strategy_spec.layers.state]:
        value = rule.params.get("atrPeriod")
        if value is None:
            continue
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            return parsed
    return 14


def ee_runtime_interval_seconds(ee_spec: ExitEngineSpec) -> int | None:
    strategy_spec = ee_spec.strategy_ee_spec
    if strategy_spec is None or strategy_spec.runtime.timeframe is None:
        return None
    return _timeframe_seconds(str(strategy_spec.runtime.timeframe))


def estimate_ee_atr(
    bars: Sequence[Mapping[str, Any]],
    index: int,
    ee_spec: ExitEngineSpec,
) -> float | None:
    values = estimate_ee_atr_series(bars, ee_spec)
    if index < 0 or index >= len(values):
        return None
    return values[index]


def estimate_ee_atr_series(
    bars: Sequence[Mapping[str, Any]],
    ee_spec: ExitEngineSpec,
) -> list[float | None]:
    period = extract_ee_atr_period(ee_spec)
    result: list[float | None] = [None] * len(bars)
    if period <= 0 or len(bars) <= 1:
        return result
    interval_seconds = ee_runtime_interval_seconds(ee_spec)
    true_ranges: list[float] = [0.0] * len(bars)
    for cursor in range(1, len(bars)):
        current = bars[cursor]
        previous = bars[cursor - 1]
        high = _coerce_float(current.get("high"), _coerce_float(current.get("close"), 0.0))
        low = _coerce_float(current.get("low"), _coerce_float(current.get("close"), 0.0))
        previous_close = _coerce_float(previous.get("close"), _coerce_float(previous.get("open"), 0.0))
        if high < low:
            high, low = low, high
        if _bar_gap_exceeds_intraday_interval(current, previous, interval_seconds=interval_seconds):
            true_ranges[cursor] = high - low
            continue
        true_ranges[cursor] = max(high - low, abs(high - previous_close), abs(low - previous_close))

    prefix: list[float] = [0.0] * (len(true_ranges) + 1)
    for cursor, value in enumerate(true_ranges):
        prefix[cursor + 1] = prefix[cursor] + value
    for cursor in range(1, len(bars)):
        start = max(1, cursor - period + 1)
        count = cursor - start + 1
        if count > 0:
            result[cursor] = (prefix[cursor + 1] - prefix[start]) / count
    return result


def _bar_gap_exceeds_intraday_interval(
    current: Mapping[str, Any],
    previous: Mapping[str, Any],
    *,
    interval_seconds: int | None,
) -> bool:
    if interval_seconds is None or interval_seconds <= 0 or interval_seconds >= 86400:
        return False
    current_ts = _parse_timestamp(current.get("timestamp") or current.get("time") or current.get("end") or current.get("start"))
    previous_ts = _parse_timestamp(previous.get("timestamp") or previous.get("time") or previous.get("end") or previous.get("start"))
    if current_ts is None or previous_ts is None:
        return False
    return (current_ts - previous_ts).total_seconds() > (interval_seconds * 2)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if value is None:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _timeframe_seconds(timeframe: str) -> int | None:
    text = str(timeframe or "").strip().lower()
    if text.startswith("bar_"):
        text = text[4:]
    unit = text[-1:] if text else ""
    raw_value = text[:-1]
    if unit not in {"s", "m", "h", "d"} or not raw_value.isdigit():
        return None
    value = max(int(raw_value), 1)
    if unit == "s":
        return value
    if unit == "m":
        return value * 60
    if unit == "h":
        return value * 3600
    return value * 86400


def _normalize_timeframe_token(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("bar_"):
        text = text[4:]
    return text


def _rule_trigger_mode(rule: EERuleSpec) -> str:
    params = rule.params
    mode = (
        params.get("triggerMode")
        or params.get("trigger_mode")
        or params.get("priceTriggerMode")
        or params.get("price_trigger_mode")
        or "realtime_price"
    )
    return str(mode or "realtime_price").strip().lower()


def _rule_monitor_timeframe(spec: ExitEngineSpec, rule: EERuleSpec) -> str | None:
    params = rule.params
    timeframe = (
        params.get("monitorTimeframe")
        or params.get("monitor_timeframe")
        or params.get("timeframe")
    )
    if timeframe is None and spec.strategy_ee_spec is not None:
        timeframe = spec.strategy_ee_spec.runtime.timeframe
    normalized = _normalize_timeframe_token(timeframe)
    return normalized or None


def _rule_trigger_due(spec: ExitEngineSpec, rule: EERuleSpec, market: EEMarketSnapshot) -> bool:
    mode = _rule_trigger_mode(rule)
    if mode in {
        "",
        "realtime",
        "real_time",
        "realtime_price",
        "real_time_price",
        "latest_price",
        "on_tick",
        "on_price_update",
    }:
        return True
    if mode in {"bar_count", "fixed_time", "scheduled_time"}:
        return True
    if mode not in {"bar_close", "bar_close_confirmed", "close_confirmed", "on_bar_close", "confirmed_bar"}:
        return True
    monitor_timeframe = _rule_monitor_timeframe(spec, rule)
    confirmed = {
        _normalize_timeframe_token(item)
        for item in market.confirmed_timeframes
        if _normalize_timeframe_token(item)
    }
    market_timeframe = _normalize_timeframe_token(market.timeframe)
    if monitor_timeframe:
        if monitor_timeframe in confirmed:
            return True
        return bool(market.is_bar_close and market_timeframe == monitor_timeframe)
    return market.is_bar_close or bool(confirmed)


def _coerce_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class EEAction(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal["NO_ACTION", "PLACE_STOP", "MOVE_STOP", "PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT", "PARTIAL_EXIT", "EXIT_POSITION", "FREEZE_EE", "NOTIFY"]
    reason: str
    target_price: float | None = Field(default=None, alias="targetPrice")
    order_type: str | None = Field(default=None, alias="orderType")
    quantity: float | None = None
    close_percent: float | None = Field(default=None, alias="closePercent")


class EEDecisionSource(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    layer: Literal["risk", "profit", "state", "none"]
    rule_id: str | None = Field(default=None, alias="ruleId")
    priority: int = 0


class EEDecision(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    decision_id: str = Field(default_factory=lambda: f"ee-decision-{uuid4().hex[:12]}", alias="decisionId")
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    ee_id: str | None = Field(default=None, alias="eeId")
    context_id: str = Field(alias="contextId")
    action: EEAction
    source: EEDecisionSource
    explanation: dict[str, Any] = Field(default_factory=dict)
    safety: dict[str, Any] = Field(default_factory=dict)


def evaluate_ee(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot) -> EEDecision:
    if spec.strategy_ee_spec is None:
        return _decision(spec, context, "NO_ACTION", "none", None, 0, "strategy_ee_missing")
    # Direct consumers may supply a V2 spec or mutate params after validation.
    # Reject invalid enabled rules before changing position state or taking an action.
    layers = spec.strategy_ee_spec.layers
    if any(rule.enabled and str(rule.type).strip().replace("_", "").lower() in {"sourceexecution", "sourcecashsessionhold"}
           for rule in (*layers.risk, *layers.profit, *layers.state)):
        raise ValueError("source_execution_owner_required")
    if sum(rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "take_profit.reference_price" for rule in layers.profit) > 1:
        raise ValueError("Only one enabled reference take-profit target may bind a position.")
    for rule in (*layers.risk, *layers.profit, *layers.state):
        if rule.enabled:
            require_executable_ee_rule(
                rule.type, rule.params, rule_id=rule.rule_id, layer=rule.layer
            )
    if context.risk.reference_trailing_points or context.orders.get("runtimeReferenceQuoteFence") is True:
        observed = _parse_timestamp(market.timestamp)
        previous = _parse_timestamp(context.risk.trailing_price_timestamp)
        if observed is not None and previous is not None and observed < previous:
            return _decision(spec, context, "NO_ACTION", "none", None, 0, "trailing_quote_out_of_order")
        if observed is not None:
            context.risk.trailing_price_timestamp = observed.isoformat()
    # Freeze the initialization observation once. Recovered active positions
    # must carry this value; a later quote may not reconstruct entry volatility.
    if context.state == "NEW" and context.risk.initial_atr is None and market.atr is not None and math.isfinite(market.atr) and market.atr > 0:
        context.risk.initial_atr = market.atr
    context.ee_id = spec.ee_spec_id
    _update_context_metrics(context, market)
    rules = spec.strategy_ee_spec.layers
    candidates: list[EEDecision] = []
    existing_stop_exit = _existing_stop_exit_candidate(spec, context, market)
    if existing_stop_exit is not None:
        candidates.append(existing_stop_exit)
    for rule in rules.state:
        _apply_state_rule(context, rule, market)
        candidate = _evaluate_state_rule(spec, context, market, rule)
        if candidate is not None:
            candidates.append(candidate)
    for rule in rules.risk:
        candidate = _evaluate_risk_rule(spec, context, market, rule)
        if candidate is not None:
            candidates.append(candidate)
    for rule in rules.profit:
        candidate = _evaluate_profit_rule(spec, context, market, rule)
        if candidate is not None:
            candidates.append(candidate)
    if not candidates:
        context.state = "ACTIVE" if context.state == "NEW" else context.state
        return _decision(spec, context, "NO_ACTION", "none", None, 0, "no_rule_triggered")
    selected = _select_ee_candidate(context, candidates)
    selected = _coerce_marketable_stop_action(spec, context, market, selected)
    _post_update_context(context, selected)
    return selected


def has_reference_take_profit(spec: ExitEngineSpec | None) -> bool:
    strategy = spec.strategy_ee_spec if spec is not None else None
    return strategy is not None and any(
        rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "take_profit.reference_price"
        for rule in strategy.layers.profit
    )


def reference_take_profit_price_from_signal(
    signal: Mapping[str, Any], spec: ExitEngineSpec,
) -> float | None:
    """Bind a named entry reference without defaults or later market observations."""
    strategy = spec.strategy_ee_spec
    references = signal.get("referenceLevels")
    if strategy is None or not isinstance(references, Mapping):
        return None
    for rule in strategy.layers.profit:
        if not rule.enabled or resolve_ee_rule_semantic(rule.type, rule.params) != "take_profit.reference_price":
            continue
        raw = references.get(rule.params.get("reference"))
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if math.isfinite(value) else None
    return None


def bind_ee_entry_references(spec: ExitEngineSpec, context: EEContext, signal: Mapping[str, Any]) -> None:
    """Seed immutable entry references; later quotes never replace them or loosen stops."""
    from .pretrade_risk import reference_stop_distance
    strategy = spec.strategy_ee_spec
    if strategy is None:
        return
    for rule in strategy.layers.risk:
        if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "hard_stop.reference_price":
            distance = reference_stop_distance({**signal, "entryPrice": context.position.entry_price,
                "side": context.position.side}, rule.params)
            if distance is not None and context.risk.initial_stop_price is None:
                stop = context.position.entry_price + (-distance if context.position.side == "long" else distance)
                _seed_initial_risk(context, stop, distance)
    for rule in strategy.layers.profit:
        if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "partial_take_profit.reference_price":
            raw = (signal.get("referenceLevels") or {}).get(rule.params["reference"])
            key = "entryReference:"+rule.rule_id
            if key not in context.orders and type(raw) in (int, float) and math.isfinite(raw):
                context.orders[key] = float(raw)
    target = reference_take_profit_price_from_signal(signal, spec)
    if target is not None and context.risk.initial_take_profit_price is None:
        context.risk = context.risk.model_copy(update={"initial_take_profit_price": target})


def initialize_ee_entry_protection(
    spec: ExitEngineSpec,
    context: EEContext,
    *,
    atr: float | None = None,
    timestamp: str | None = None,
    timeframe: str | None = None,
) -> dict[str, Any]:
    """Seed entry protection through EE V2 and return its executable price targets."""

    if context.risk.initial_atr is None and atr is not None and math.isfinite(atr) and atr > 0:
        context.risk.initial_atr = atr
    decision = evaluate_ee(
        spec,
        context,
        EEMarketSnapshot(
            price=context.position.entry_price,
            timestamp=timestamp,
            timeframe=timeframe,
            atr=atr,
            isBarClose=True,
            confirmedTimeframes=[timeframe] if timeframe else [],
        ),
    )
    if decision.action.type in {"PLACE_STOP", "MOVE_STOP"} and decision.action.target_price is not None:
        context.risk.current_stop_price = float(decision.action.target_price)
    stop_price = context.risk.current_stop_price or context.risk.initial_stop_price
    stop_rule_id = context.risk.current_stop_rule_id if stop_price is not None else None
    take_profit_price = context.risk.current_take_profit_price
    take_profit_rule_id: str | None = None
    initial_risk = context.risk.initial_risk_points
    strategy_spec = spec.strategy_ee_spec
    reference_rule = next((
        rule for rule in strategy_spec.layers.profit
        if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "take_profit.reference_price"
    ), None) if strategy_spec is not None else None
    if reference_rule is not None:
        take_profit_price = context.risk.current_take_profit_price
        take_profit_rule_id = reference_rule.rule_id
    if reference_rule is None and strategy_spec is not None and initial_risk is not None and initial_risk > 0:
        for rule in strategy_spec.layers.profit:
            if not rule.enabled:
                continue
            semantic = resolve_ee_rule_semantic(rule.type, rule.params)
            if semantic in {"take_profit.fixed_points", "take_profit.atr_multiple"}:
                distance = _fixed_take_profit_distance(context, rule)
                take_profit_price = _price_at_profit_points(context, distance)
                context.risk.current_take_profit_price = take_profit_price
                take_profit_rule_id = rule.rule_id
                break
            if semantic != "take_profit.rr":
                continue
            rr = _first_positive_float_param(rule.params, "rr")
            if rr > 0:
                take_profit_price = _price_at_profit_points(context, initial_risk * rr)
                context.risk.current_take_profit_price = take_profit_price
                take_profit_rule_id = rule.rule_id
            break
    if reference_rule is None and strategy_spec is not None and atr is not None and atr > 0:
        for rule in strategy_spec.layers.profit:
            if not rule.enabled or resolve_ee_rule_semantic(rule.type, rule.params) != "trailing_stop.atr":
                continue
            if float(rule.params.get("activateAtRR") or 0) != 0:
                continue
            multiplier = _first_positive_float_param(rule.params, "atrMultiple")
            risk_ratio = _first_positive_float_param(rule.params, "riskRatio")
            if multiplier > 0 and risk_ratio > 0:
                take_profit_price = _price_at_profit_points(context, atr * multiplier * risk_ratio)
                context.risk.current_take_profit_price = take_profit_price
                take_profit_rule_id = rule.rule_id
            break
    return {
        "stopLoss": stop_price,
        "takeProfit": take_profit_price,
        "initialRiskPoints": initial_risk,
        "stopRuleId": stop_rule_id,
        "takeProfitRuleId": take_profit_rule_id,
        **({"entryDecision": decision} if reference_rule is not None and decision.action.type == "EXIT_POSITION" else {}),
    }


def _update_context_metrics(context: EEContext, market: EEMarketSnapshot) -> None:
    position = context.position
    position.current_price = market.price
    market_high = _finite_float(market.high, default=market.price)
    market_low = _finite_float(market.low, default=market.price)
    if market_low > market_high:
        market_low, market_high = market_high, market_low
    high = market_high if context.state_metrics.high_watermark is None else max(context.state_metrics.high_watermark, market_high)
    low = market_low if context.state_metrics.low_watermark is None else min(context.state_metrics.low_watermark, market_low)
    context.state_metrics.high_watermark = high
    context.state_metrics.low_watermark = low
    favorable = market.price - position.entry_price if position.side == "long" else position.entry_price - market.price
    favorable_extreme = (
        market_high - position.entry_price
        if position.side == "long"
        else position.entry_price - market_low
    )
    adverse_extreme = (
        position.entry_price - market_low
        if position.side == "long"
        else market_high - position.entry_price
    )
    context.risk.unrealized_pnl_points = favorable
    context.state_metrics.mfe_points = max(context.state_metrics.mfe_points, favorable_extreme)
    context.state_metrics.mae_points = max(context.state_metrics.mae_points, adverse_extreme)
    if context.risk.initial_risk_points:
        context.risk.current_rr = favorable / context.risk.initial_risk_points


def _stop_crossed(context: EEContext, market: EEMarketSnapshot, stop_price: float) -> bool:
    return (
        market.price <= stop_price
        if context.position.side == "long"
        else market.price >= stop_price
    )


def _existing_stop_exit_candidate(
    spec: ExitEngineSpec,
    context: EEContext,
    market: EEMarketSnapshot,
) -> EEDecision | None:
    stop_price = context.risk.current_stop_price
    if stop_price is None:
        return None
    if not _stop_crossed(context, market, float(stop_price)):
        return None
    return _decision(
        spec,
        context,
        "EXIT_POSITION",
        "risk",
        context.risk.current_stop_rule_id,
        95,
        "current_stop_crossed",
        target_price=float(stop_price),
        extra_explanation={
            "stopThresholdPrice": float(stop_price),
            "breachPoints": abs(market.price - float(stop_price)),
            "sourceStop": "currentStopPrice",
            "sourceStopRuleId": context.risk.current_stop_rule_id,
        },
    )


def _coerce_marketable_stop_action(
    spec: ExitEngineSpec,
    context: EEContext,
    market: EEMarketSnapshot,
    decision: EEDecision,
) -> EEDecision:
    if decision.action.type not in {"PLACE_STOP", "MOVE_STOP"}:
        return decision
    target_price = decision.action.target_price
    if target_price is None:
        return decision
    if not _stop_crossed(context, market, float(target_price)):
        return decision
    explanation = dict(decision.explanation)
    explanation.update(
        {
            "stopThresholdPrice": float(target_price),
            "breachPoints": abs(market.price - float(target_price)),
            "sourceStopAction": decision.action.type,
        }
    )
    return _decision(
        spec,
        context,
        "EXIT_POSITION",
        decision.source.layer,
        decision.source.rule_id,
        max(decision.source.priority, 95),
        "stop_crossed",
        target_price=float(target_price),
        order_type=decision.action.order_type,
        extra_explanation=explanation,
    )


def _apply_state_rule(context: EEContext, rule: EERuleSpec, market: EEMarketSnapshot) -> None:
    if not rule.enabled:
        return
    if resolve_ee_rule_semantic(rule.type, rule.params) == "reverse_signal.reduce_then_close":
        return
    if context.risk.current_rr >= 1.5:
        context.state = "TRAILING"
    elif context.risk.current_rr >= 1.0:
        context.state = "PROTECTED"


def _evaluate_state_rule(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot, rule: EERuleSpec) -> EEDecision | None:
    if not rule.enabled:
        return None
    semantic = resolve_ee_rule_semantic(rule.type, rule.params)
    if semantic != "reverse_signal.reduce_then_close":
        if semantic == "session_close.flatten":
            if not _rule_trigger_due(spec, rule, market):
                return None
            timestamp = _parse_timestamp(market.timestamp)
            timezone_name = str(rule.params.get("timezone") or "America/New_York")
            flatten_at = _parse_local_clock(rule.params.get("flattenAt") or rule.params.get("time") or "15:55")
            if timestamp is None or flatten_at is None:
                return None
            local = timestamp.astimezone(ZoneInfo(timezone_name))
            if local.time() >= flatten_at:
                return _decision(spec, context, "EXIT_POSITION", "state", rule.rule_id, 98, "session_close_flatten", target_price=market.price, extra_explanation={"timezone": timezone_name, "flattenAt": flatten_at.isoformat(timespec="minutes"), "localTimestamp": local.isoformat()})
            return None
        if semantic == "trend_invalidation.close_confirmed":
            return _evaluate_trend_invalidation_rule(spec, context, market, rule)
        if semantic in {"emergency_exit.engine_or_order_error", "emergency_exit.account_risk_intent"}:
            return _evaluate_emergency_exit_rule(spec, context, rule, layer="state")
        return None
    if not _rule_trigger_due(spec, rule, market):
        return None
    signal_side = market.signal_side or ee_signal_context_from_action(market.signal_action)[1]
    if signal_side is None or signal_side == context.position.side:
        return None
    ownership_scope = str(rule.params.get("ownershipScope") or "any_route").strip().lower()
    if ownership_scope == "entry_route_only":
        owner_route_key = str(context.position.owner_route_key or "").strip()
        signal_route_key = str(market.signal_route_key or "").strip()
        if not owner_route_key or not signal_route_key or signal_route_key != owner_route_key:
            return None
    elif ownership_scope != "any_route":
        return None
    policy = str(rule.params.get("policy") or "reduce_then_close").strip().lower()
    if policy == "ignore":
        return None
    if policy == "reduce_only":
        return _decision(
            spec,
            context,
            "PARTIAL_EXIT",
            "state",
            rule.rule_id,
            75,
            "reverse_signal",
            target_price=market.price,
            close_percent=0.5,
            extra_explanation={
                "policy": policy,
                "signalAction": market.signal_action,
                "signalSide": signal_side,
                "positionSide": context.position.side,
                "ownershipScope": ownership_scope,
                "ownerRouteKey": context.position.owner_route_key,
                "signalRouteKey": market.signal_route_key,
            },
        )
    if policy not in {"reduce_then_close", "close_immediately", "close_only"}:
        return None
    return _decision(
        spec,
        context,
        "EXIT_POSITION",
        "state",
        rule.rule_id,
        75,
        "reverse_signal",
        target_price=market.price,
        extra_explanation={
            "policy": policy,
            "signalAction": market.signal_action,
            "signalSide": signal_side,
            "positionSide": context.position.side,
            "ownershipScope": ownership_scope,
            "ownerRouteKey": context.position.owner_route_key,
            "signalRouteKey": market.signal_route_key,
        },
    )


def _evaluate_trend_invalidation_rule(
    spec: ExitEngineSpec,
    context: EEContext,
    market: EEMarketSnapshot,
    rule: EERuleSpec,
) -> EEDecision | None:
    if not _rule_trigger_due(spec, rule, market):
        return None
    params = rule.params
    invalidated = (
        params.get("triggered") is True
        or params.get("invalidated") is True
        or params.get("trendValid") is False
        or params.get("trend_valid") is False
    )
    if not invalidated:
        return None
    return _decision(
        spec,
        context,
        "EXIT_POSITION",
        "state",
        rule.rule_id,
        70,
        "trend_invalidation",
        target_price=market.price,
        extra_explanation={
            "triggerMode": _rule_trigger_mode(rule),
            "monitorTimeframe": _rule_monitor_timeframe(spec, rule),
            "trendInvalidated": True,
        },
    )


def _evaluate_risk_rule(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot, rule: EERuleSpec) -> EEDecision | None:
    if not rule.enabled:
        return None
    params = rule.params
    semantic = resolve_ee_rule_semantic(rule.type, params)
    if semantic == "hard_stop.reference_price":
        points = context.risk.reference_trailing_points.get(params.get("reference"))
        if points is not None:
            initial = context.risk.initial_stop_price
            if initial is None:
                initial = trailing_reference_price(context, context.position.entry_price, points, stop=True)
                _seed_initial_risk(context, initial, points)
            candidate = trailing_reference_price(context, market.price, points, stop=True)
            tighter = max if context.position.side == "long" else min
            stop = tighter(initial, candidate)
            if context.risk.effective_stop_price is not None:
                stop = tighter(stop, context.risk.effective_stop_price)
            if stop <= 0:
                return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100,
                                 "invalid_reference_stop", target_price=market.price)
            context.risk.effective_stop_price = stop
            return _move_stop_if_tighter(spec, context, rule, stop, "risk", 65)
        reference = context.risk.effective_stop_price or context.risk.initial_stop_price
        if reference is None:
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100, "required_reference_stop_missing", target_price=market.price, extra_explanation={"required": True})
        stop = _normalize_stop_price(context, reference)
        risk_points = context.risk.initial_risk_points
        if risk_points is None:
            risk_points = (
                context.position.entry_price - stop
                if context.position.side == "long"
                else stop - context.position.entry_price
            )
            if risk_points <= 0:
                return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100, "invalid_reference_stop", target_price=market.price)
            _seed_initial_risk(context, stop, risk_points)
        if not _rule_trigger_due(spec, rule, market):
            return None
        crossed = market.price <= stop if context.position.side == "long" else market.price >= stop
        if crossed:
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 99, "reference_stop_crossed", target_price=stop, order_type=rule.params.get("orderType"), extra_explanation={"effectiveStopPrice": stop, "initialRiskPoints": risk_points})
        return _move_stop_if_tighter(spec, context, rule, stop, "risk", 65)
    if semantic == "hard_stop.fixed_points":
        value = float(params.get("value") or 0)
        if value <= 0:
            return None
        raw_stop = context.position.entry_price - value if context.position.side == "long" else context.position.entry_price + value
        stop = _normalize_stop_price(context, raw_stop)
        _seed_initial_risk(context, stop, value)
        if not _rule_trigger_due(spec, rule, market):
            return None
        crossed = market.price <= stop if context.position.side == "long" else market.price >= stop
        if crossed:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                90,
                "hard_stop_crossed",
                target_price=stop,
                order_type=params.get("orderType"),
                extra_explanation={
                    "hardStopPoints": value,
                    "rawHardStopPoints": value,
                    "rawStopThresholdPrice": raw_stop,
                    "stopThresholdPrice": stop,
                    **_price_increment_explanation(context),
                },
            )
        return _move_stop_if_tighter(spec, context, rule, raw_stop, "risk", 60)
    if semantic == "hard_stop.percent":
        percent = _first_positive_float_param(params, "value")
        if percent <= 0:
            return None
        risk_points = abs(context.position.entry_price * percent)
        if risk_points <= 0:
            return None
        raw_stop = context.position.entry_price - risk_points if context.position.side == "long" else context.position.entry_price + risk_points
        stop = _normalize_stop_price(context, raw_stop)
        _seed_initial_risk(context, stop, risk_points)
        if not _rule_trigger_due(spec, rule, market):
            return None
        crossed = market.price <= stop if context.position.side == "long" else market.price >= stop
        if crossed:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                90,
                "percent_hard_stop_crossed",
                target_price=stop,
                order_type=params.get("orderType"),
                extra_explanation={
                    "percent": percent,
                    "hardStopPoints": risk_points,
                    "rawHardStopPoints": risk_points,
                    "rawStopThresholdPrice": raw_stop,
                    "stopThresholdPrice": stop,
                    **_price_increment_explanation(context),
                },
            )
        return _move_stop_if_tighter(spec, context, rule, raw_stop, "risk", 60)
    if semantic == "hard_stop.atr_multiple" and market.atr is not None:
        multiplier = _first_positive_float_param(params, "value")
        if multiplier <= 0:
            return None
        risk_points = market.atr * multiplier
        raw_stop = context.position.entry_price - risk_points if context.position.side == "long" else context.position.entry_price + risk_points
        stop = _normalize_stop_price(context, raw_stop)
        _seed_initial_risk(context, stop, risk_points)
        if not _rule_trigger_due(spec, rule, market):
            return None
        crossed = market.price <= stop if context.position.side == "long" else market.price >= stop
        if crossed:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                90,
                "atr_hard_stop_crossed",
                target_price=stop,
                order_type=params.get("orderType"),
                extra_explanation={
                    "atrMultiple": multiplier,
                    "atr": market.atr,
                    "hardStopPoints": risk_points,
                    "rawHardStopPoints": risk_points,
                    "rawStopThresholdPrice": raw_stop,
                    "stopThresholdPrice": stop,
                    **_price_increment_explanation(context),
                },
            )
        return _move_stop_if_tighter(spec, context, rule, raw_stop, "risk", 60)
    if semantic == "max_unrealized_loss.points":
        if not _rule_trigger_due(spec, rule, market):
            return None
        value = float(params.get("value") or 0)
        if value > 0 and context.risk.unrealized_pnl_points <= -value:
            threshold_price = (
                context.position.entry_price - value
                if context.position.side == "long"
                else context.position.entry_price + value
            )
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                85,
                "max_unrealized_loss",
                target_price=threshold_price,
                extra_explanation={
                    "maxLossPoints": value,
                    "lossThresholdPrice": threshold_price,
                    "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
                },
            )
    if semantic == "time_stop.not_profitable":
        if not _rule_trigger_due(spec, rule, market):
            return None
        max_bars = int(params.get("maxHoldingBars") or 0)
        if max_bars > 0 and context.state_metrics.holding_bars >= max_bars and context.risk.unrealized_pnl_points <= 0:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                80,
                "time_stop_not_profitable",
                extra_explanation={
                    "maxHoldingBars": max_bars,
                    "holdingBars": context.state_metrics.holding_bars,
                    "onlyWhenNotProfitable": params.get("onlyWhenNotProfitable", True),
                    "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
                },
            )
    if semantic == "time_stop.mfe_below_rr":
        if not _rule_trigger_due(spec, rule, market):
            return None
        after_bars = int(params.get("afterBars") or params.get("minHoldingBars") or 0)
        threshold = float(params.get("minMfeRR") or params.get("mfeBelowRR") or 0)
        initial_risk = context.risk.initial_risk_points or 0
        mfe_rr = context.state_metrics.mfe_points / initial_risk if initial_risk > 0 else None
        if after_bars > 0 and context.state_metrics.holding_bars >= after_bars and mfe_rr is not None and mfe_rr < threshold:
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 82, "time_stop_mfe_below_rr", target_price=market.price, extra_explanation={"holdingBars": context.state_metrics.holding_bars, "afterBars": after_bars, "mfeRR": mfe_rr, "minMfeRR": threshold})
    if semantic == "time_stop.max_holding":
        if not _rule_trigger_due(spec, rule, market):
            return None
        max_bars = int(params.get("maxBars") or params.get("maxHoldingBars") or 0)
        max_seconds = int(params.get("maxSeconds") or params.get("maxHoldingSeconds") or 0)
        exceeded = (max_bars > 0 and context.state_metrics.holding_bars >= max_bars) or (max_seconds > 0 and context.state_metrics.holding_seconds >= max_seconds)
        if exceeded:
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 81, "time_stop_max_holding", target_price=market.price, extra_explanation={"holdingBars": context.state_metrics.holding_bars, "holdingSeconds": context.state_metrics.holding_seconds, "maxBars": max_bars, "maxSeconds": max_seconds})
    if semantic == "stale_data.freeze_or_exit":
        max_age = float(params.get("maxDataAgeSeconds") or 0)
        if max_age > 0 and market.data_age_seconds is not None and market.data_age_seconds > max_age:
            action = "EXIT_POSITION" if params.get("exitIfPositionOpen") is True else "FREEZE_EE"
            return _decision(
                spec,
                context,
                action,
                "risk",
                rule.rule_id,
                95,
                "stale_data",
                extra_explanation={
                    "maxDataAgeSeconds": max_age,
                    "dataAgeSeconds": market.data_age_seconds,
                    "exitIfPositionOpen": params.get("exitIfPositionOpen") is True,
                    "conclusion": action,
                },
            )
    if semantic in {"emergency_exit.engine_or_order_error", "emergency_exit.account_risk_intent"}:
        return _evaluate_emergency_exit_rule(spec, context, rule, layer="risk")
    return None


def _evaluate_emergency_exit_rule(
    spec: ExitEngineSpec,
    context: EEContext,
    rule: EERuleSpec,
    *,
    layer: Literal["risk", "state"] = "state",
) -> EEDecision | None:
    params = rule.params
    trigger = str(params.get("trigger") or "").strip().lower()
    triggered = (
        (
            trigger == "account_risk_exit_intent"
            and context.account_risk_exit_intent
        )
        or (
            trigger != "account_risk_exit_intent"
            and (
                context.state == "ERROR"
                or params.get("triggered") is True
                or params.get("engineError") is True
                or params.get("orderError") is True
            )
        )
    )
    if not triggered:
        return None
    return _decision(
        spec,
        context,
        "EXIT_POSITION",
        layer,
        rule.rule_id,
        100,
        "emergency_exit",
        extra_explanation={
            "engineError": params.get("engineError") is True or context.state == "ERROR",
            "orderError": params.get("orderError") is True,
            "accountRiskExitIntent": context.account_risk_exit_intent,
            "triggered": True,
        },
    )


def _fixed_take_profit_distance(context: EEContext, rule: EERuleSpec) -> float:
    value = float(rule.params['valueBySide'][context.position.side]
                  if 'valueBySide' in rule.params else rule.params["value"])
    if rule.params["mode"] == "atr_multiple":
        if context.risk.initial_atr is None:
            raise ValueError("ATR take profit requires the persisted entry ATR; current ATR cannot replace it")
        return value * context.risk.initial_atr
    return value


def _evaluate_profit_rule(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot, rule: EERuleSpec) -> EEDecision | None:
    if not rule.enabled:
        return None
    params = rule.params
    semantic = resolve_ee_rule_semantic(rule.type, params)
    if semantic == "partial_take_profit.reference_price":
        if context.triggered_rules.get(rule.rule_id, {}).get("triggered"):
            return None
        key = "entryReference:"+rule.rule_id
        reference = context.orders.get(key)
        points = context.risk.reference_trailing_points.get(params["reference"])
        frozen = context.orders.get("frozenReferenceTakeProfit:" + rule.rule_id) if points is None else None
        if type(frozen) in (int, float) and math.isfinite(frozen) and frozen > 0:
            reference = frozen
        else:
            frozen = None
        if points is not None:
            reference, crossed = _trailing_take_profit(context, market, points, reference)
            context.orders[key] = reference
            if not crossed:
                return None
        if not isinstance(reference, (int, float)) or not math.isfinite(reference):
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100,
                             "required_reference_take_profit_missing", target_price=market.price)
        target = _normalize_stop_price(context, reference)
        valid = target > context.position.entry_price if context.position.side == "long" else target < context.position.entry_price
        if not valid and points is None and frozen is None:
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100,
                             "invalid_reference_take_profit", target_price=market.price)
        if _rule_trigger_due(spec, rule, market) and _take_profit_already_crossed(context, market, target):
            quantity = min(float(params["closeQuantity"]), context.position.quantity)
            return _decision(spec, context, "PARTIAL_EXIT", "profit", rule.rule_id, 25,
                "partial_take_profit_reference_price", target_price=target,
                close_percent=quantity/context.position.quantity,
                extra_explanation={"takeProfitThresholdPrice": target, "closeQuantity": quantity})
        return None
    if semantic == "take_profit.reference_price":
        points = context.risk.reference_trailing_points.get(params["reference"])
        if points is not None:
            target, crossed = _trailing_take_profit(context, market, points, context.risk.current_take_profit_price)
            context.risk.current_take_profit_price = target
            if crossed and _rule_trigger_due(spec, rule, market):
                return _decision(spec, context, "EXIT_POSITION", "profit", rule.rule_id, 40,
                                 "take_profit_reference_price", target_price=target,
                                 order_type=params.get("orderType"),
                                 extra_explanation={"takeProfitThresholdPrice": target})
            return None
        reference = context.risk.manual_take_profit_price or context.risk.initial_take_profit_price
        if reference is None or not math.isfinite(reference):
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100,
                             "required_reference_take_profit_missing", target_price=market.price)
        # The entry reference is immutable. A restored position must carry it;
        # current quotes and updated source features cannot reconstruct it.
        target = _normalize_stop_price(context, reference)
        context.risk.current_take_profit_price = target
        valid = target > context.position.entry_price if context.position.side == "long" else target < context.position.entry_price
        if not valid and context.risk.manual_take_profit_price is None:
            return _decision(spec, context, "EXIT_POSITION", "risk", rule.rule_id, 100,
                             "invalid_reference_take_profit", target_price=market.price,
                             extra_explanation={"takeProfitThresholdPrice": target})
        if _take_profit_already_crossed(context, market, target):
            return _decision(spec, context, "EXIT_POSITION", "profit", rule.rule_id, 40,
                             "take_profit_reference_price", target_price=target,
                             order_type=params.get("orderType"),
                             extra_explanation={"takeProfitThresholdPrice": target})
        return None
    immediate_trailing = (
        semantic == "trailing_stop.atr"
        and float(params.get("activateAtRR") or 0) <= 0
    )
    if not context.risk.initial_risk_points and semantic != "take_profit.percent" and not immediate_trailing:
        return None
    if semantic == "protection.staged":
        return _evaluate_main_protection(spec, context, market, rule)
    if semantic in {"take_profit.fixed_points", "take_profit.atr_multiple"}:
        if semantic == "take_profit.atr_multiple" and context.risk.initial_atr is None:
            # Report the missing target input without blocking a valid hard-stop
            # or emergency close candidate in the same evaluation.
            return _decision(spec, context, "NOTIFY", "profit", rule.rule_id, 1,
                             "take_profit_missing_entry_atr", extra_explanation={"missingInput": "initialAtr"})
        distance = _fixed_take_profit_distance(context, rule)
        target = _price_at_profit_points(context, distance)
        if _rule_trigger_due(spec, rule, market) and _take_profit_already_crossed(context, market, target):
            return _decision(spec, context, "EXIT_POSITION", "profit", rule.rule_id, 40,
                             semantic.replace(".", "_"), target_price=target, order_type=params.get("orderType"),
                             extra_explanation={"takeProfitPoints": distance, "takeProfitThresholdPrice": target,
                                                "initialAtr": context.risk.initial_atr})
        return None
    if semantic == "take_profit.rr":
        if not _rule_trigger_due(spec, rule, market):
            return None
        rr = float(params.get("rr") or 0)
        trailing_rule = _enabled_trailing_atr_rule(spec)
        if trailing_rule is not None and _trailing_atr_is_activated(context, trailing_rule):
            return None
        if rr > 0:
            target_price = _price_at_profit_points(
                context,
                context.risk.initial_risk_points * rr,
            )
            if _has_enabled_trailing_atr(spec):
                if _take_profit_already_crossed(context, market, target_price):
                    return None
                return _move_take_profit_if_tighter(
                    spec,
                    context,
                    rule,
                    target_price,
                    "profit",
                    40,
                    "initial_take_profit",
                    {
                        "rr": rr,
                        "initialRiskPoints": context.risk.initial_risk_points,
                        "takeProfitPoints": context.risk.initial_risk_points * rr,
                        "takeProfitThresholdPrice": target_price,
                        "takeProfitRole": "initial_target",
                    },
                )
            if context.risk.current_rr < rr:
                return None
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "profit",
                rule.rule_id,
                40,
                "take_profit_rr",
                target_price=target_price,
                order_type=params.get("orderType"),
                extra_explanation={
                    "rr": rr,
                    "initialRiskPoints": context.risk.initial_risk_points,
                    "takeProfitPoints": context.risk.initial_risk_points * rr,
                    "takeProfitThresholdPrice": target_price,
                },
            )
    if semantic == "take_profit.percent":
        if not _rule_trigger_due(spec, rule, market):
            return None
        percent = _first_positive_float_param(params, "percent", "pct", "value")
        if percent > 0:
            profit_points = abs(context.position.entry_price * percent)
            threshold_price = _price_at_profit_points(context, profit_points)
            crossed = market.price >= threshold_price if context.position.side == "long" else market.price <= threshold_price
            if crossed:
                return _decision(
                    spec,
                    context,
                    "EXIT_POSITION",
                    "profit",
                    rule.rule_id,
                    40,
                    "take_profit_percent",
                    target_price=threshold_price,
                    order_type=params.get("orderType"),
                    extra_explanation={
                        "percent": percent,
                        "takeProfitPoints": profit_points,
                        "takeProfitThresholdPrice": threshold_price,
                    },
                )
    if semantic == "break_even.after_rr":
        if not _rule_trigger_due(spec, rule, market):
            return None
        activate = float(params.get("activateAtRR") or 0)
        if activate > 0 and context.risk.current_rr >= activate:
            offset = float(params.get("offset") or 0)
            offset_ticks = float(params.get("offsetTicks") or 0)
            if offset_ticks:
                offset += offset_ticks * resolve_min_price_increment(context.position.symbol)
            stop = context.position.entry_price + offset if context.position.side == "long" else context.position.entry_price - offset
            # Crossing the activation threshold may precede reaching the
            # configured floor. Arm it only once the stop is placeable; an
            # already armed stop is tested separately on each observation.
            if _stop_crossed(context, market, _normalize_stop_price(context, stop)):
                return None
            return _move_stop_if_tighter(spec, context, rule, stop, "profit", 35)
    if semantic == "trailing_stop.atr" and market.atr is not None:
        if not _rule_trigger_due(spec, rule, market):
            return None
        activate = float(params.get("activateAtRR") or 0)
        multiplier = _first_positive_float_param(params, "atrMultiple")
        risk_ratio = _first_positive_float_param(params, "riskRatio")
        # A trailing stop is armed by the best favourable excursion, not by
        # the last price.  A bar can reach the activation RR and retrace
        # before the next evaluation; using current_rr in that case silently
        # leaves the initial hard stop in place despite a persisted watermark.
        initial_risk = context.risk.initial_risk_points
        mfe_rr = (
            context.state_metrics.mfe_points / initial_risk
            if initial_risk is not None and initial_risk > 0
            else None
        )
        is_activated = _trailing_atr_is_activated(context, rule)
        if is_activated and multiplier > 0:
            watermark = context.state_metrics.high_watermark if context.position.side == "long" else context.state_metrics.low_watermark
            if watermark is None:
                return None
            stop = watermark - market.atr * multiplier if context.position.side == "long" else watermark + market.atr * multiplier
            stop_decision = _move_stop_if_tighter(spec, context, rule, stop, "profit", 30)
            take_profit_decision = None
            if risk_ratio > 0:
                take_profit_distance = market.atr * multiplier * risk_ratio
                take_profit = market.price + take_profit_distance if context.position.side == "long" else market.price - take_profit_distance
                take_profit_decision = _move_take_profit_if_changed(
                    spec,
                    context,
                    rule,
                    take_profit,
                    "profit",
                    29,
                    "trail_take_profit",
                    {
                        "activateAtRR": activate,
                        "activationRR": mfe_rr,
                        "activationMetric": "mfe_rr",
                        "atr": market.atr,
                        "atrMultiple": multiplier,
                        "riskRatio": risk_ratio,
                        "latestPrice": market.price,
                        "trailingTakeProfitDistance": take_profit_distance,
                        "trailingTakeProfitPrice": take_profit,
                        "takeProfitRole": "trailing_target",
                    },
                )
            if stop_decision is not None and take_profit_decision is not None:
                last_action = context.orders.get(f"{rule.rule_id}:lastProtectionAction")
                return take_profit_decision if last_action == "stop" else stop_decision
            return stop_decision or take_profit_decision
    if semantic == "partial_take_profit.rr_ladder":
        if not _rule_trigger_due(spec, rule, market):
            return None
        for level in params.get("levels") or []:
            at_rr = float(level.get("atRR") or 0)
            key = f"{rule.rule_id}:{at_rr}"
            if at_rr > 0 and context.risk.current_rr >= at_rr and not context.triggered_rules.get(key, {}).get("triggered"):
                close_percent = float(level.get("closePercent") or 0)
                target_price = _price_at_profit_points(
                    context,
                    context.risk.initial_risk_points * at_rr,
                )
                return _decision(
                    spec,
                    context,
                    "PARTIAL_EXIT",
                    "profit",
                    rule.rule_id,
                    25,
                    "partial_take_profit",
                    target_price=target_price,
                    close_percent=close_percent,
                    extra_explanation={
                        "atRR": at_rr,
                        "closePercent": close_percent,
                        "initialRiskPoints": context.risk.initial_risk_points,
                        "takeProfitPoints": context.risk.initial_risk_points * at_rr,
                        "takeProfitThresholdPrice": target_price,
                    },
                )
    if semantic == "profit_giveback.percent":
        activate = float(params.get("activateAtRR") or 0)
        giveback = float(params.get("maxGivebackPercent") or 0)
        min_mfe_atr_multiple = float(
            params.get("minMfeAtrMultiple")
            or params.get("minProfitAtrMultiple")
            or params.get("activateAtAtrMultiple")
            or 1.0
        )
        min_mfe_points = market.atr * min_mfe_atr_multiple if market.atr is not None else None
        if (
            context.risk.current_rr >= activate
            and giveback > 0
            and min_mfe_points is not None
            and context.state_metrics.mfe_points >= min_mfe_points
        ):
            allowed = context.state_metrics.mfe_points * (1 - giveback / 100)
            if context.risk.unrealized_pnl_points <= allowed:
                threshold_price = (
                    context.position.entry_price + allowed
                    if context.position.side == "long"
                    else context.position.entry_price - allowed
                )
                return _decision(
                    spec,
                    context,
                    "EXIT_POSITION",
                    "profit",
                    rule.rule_id,
                    20,
                    "profit_giveback",
                    target_price=threshold_price,
                    extra_explanation={
                        "activateAtRR": activate,
                        "maxGivebackPercent": giveback,
                        "minMfeAtrMultiple": min_mfe_atr_multiple,
                        "minMfePoints": min_mfe_points,
                        "allowedProfitPoints": allowed,
                        "givebackPoints": context.state_metrics.mfe_points - context.risk.unrealized_pnl_points,
                        "givebackThresholdPrice": threshold_price,
                        "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
                    },
                )
    return None


def _evaluate_main_protection(
    spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot, rule: EERuleSpec
) -> EEDecision | None:
    plan = MainProtectionPlan.model_validate(rule.params)
    timeframe = _rule_monitor_timeframe(spec, rule)
    bar_due = market.is_bar_close
    if bar_due and timeframe is not None:
        available = {_normalize_timeframe_token(market.timeframe)} | {
            _normalize_timeframe_token(value) for value in market.confirmed_timeframes
        }
        bar_due = timeframe in available
    if not _rule_trigger_due(spec, rule, market):
        return None
    watermark = (
        context.state_metrics.high_watermark if context.position.side == "long"
        else context.state_metrics.low_watermark
    )
    if watermark is None:
        return None
    bar = None
    key = market.timestamp or (str(market.bar_index) if market.bar_index is not None else None)
    if bar_due and key is not None and all(
        value is not None for value in (market.open, market.high, market.low)
    ):
        bar = ProtectionBar(
            key=key, open=market.open, high=market.high, low=market.low, close=market.price,
            atr=market.atr if market.atr is not None and market.atr > 0 else None,
            volume=market.volume,
            averageVolume=market.average_volume,
        )
    state = context.protection_states.setdefault(rule.rule_id, MainProtectionState())
    previous_stage = state.stage_id
    stop = advance_main_protection(
        plan, state, side=context.position.side, entry_price=context.position.entry_price,
        profit_r=context.risk.current_rr,
        mfe_r=context.state_metrics.mfe_points / context.risk.initial_risk_points,
        mfe_points=context.state_metrics.mfe_points, watermark=watermark,
        holding_bars=context.state_metrics.holding_bars, atr=market.atr, completed_bar=bar,
        bar_due=bar_due,
    )
    if stop is None:
        return None
    decision = _move_stop_if_tighter(spec, context, rule, stop, "profit", 30)
    if decision is not None:
        decision.explanation.update({
            "protectionStageId": state.stage_id,
            "previousProtectionStageId": previous_stage,
            "protectionReference": plan.stages[state.stage_index].reference.mode,
            "protectionUpdateOn": plan.stages[state.stage_index].update_on,
        })
    return decision


def _parse_local_clock(value: Any) -> time | None:
    text = str(value or "").strip()
    for pattern in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, pattern).time()
        except ValueError:
            continue
    return None


def _select_ee_candidate(context: EEContext, candidates: list[EEDecision]) -> EEDecision:
    terminal_candidates = [
        candidate
        for candidate in candidates
        if candidate.action.type in {"EXIT_POSITION", "PARTIAL_EXIT", "FREEZE_EE"}
    ]
    if terminal_candidates:
        return sorted(terminal_candidates, key=lambda item: item.source.priority, reverse=True)[0]
    stop_candidates = [
        candidate
        for candidate in candidates
        if candidate.action.type in {"PLACE_STOP", "MOVE_STOP"}
        and candidate.action.target_price is not None
    ]
    if stop_candidates:
        if context.position.side == "long":
            return max(
                stop_candidates,
                key=lambda item: (float(item.action.target_price), item.source.priority),
            )
        return min(
            stop_candidates,
            key=lambda item: (float(item.action.target_price), -item.source.priority),
        )
    return sorted(candidates, key=lambda item: item.source.priority, reverse=True)[0]


def _move_stop_if_tighter(
    spec: ExitEngineSpec,
    context: EEContext,
    rule: EERuleSpec,
    stop: float,
    layer: Literal["risk", "profit"],
    priority: int,
) -> EEDecision | None:
    raw_stop = stop
    stop = _normalize_stop_price(context, raw_stop)
    explanation = {
        "rawStopThresholdPrice": raw_stop,
        "stopThresholdPrice": stop,
        **_price_increment_explanation(context),
    }
    current = context.risk.current_stop_price
    if current is None:
        return _decision(
            spec,
            context,
            "PLACE_STOP",
            layer,
            rule.rule_id,
            priority,
            "initial_stop",
            target_price=stop,
            order_type=rule.params.get("orderType"),
            extra_explanation=explanation,
        )
    tighter = stop > current if context.position.side == "long" else stop < current
    if tighter:
        return _decision(
            spec,
            context,
            "MOVE_STOP",
            layer,
            rule.rule_id,
            priority,
            "tighten_stop",
            target_price=stop,
            order_type=rule.params.get("orderType"),
            extra_explanation=explanation,
        )
    return None


def _move_take_profit_if_tighter(
    spec: ExitEngineSpec,
    context: EEContext,
    rule: EERuleSpec,
    take_profit: float,
    layer: Literal["risk", "profit"],
    priority: int,
    reason: str,
    explanation: dict[str, Any] | None = None,
) -> EEDecision | None:
    current = context.risk.current_take_profit_price
    extra_explanation = {
        "previousTakeProfitPrice": current,
        **(explanation or {}),
    }
    if current is None:
        return _decision(
            spec,
            context,
            "PLACE_TAKE_PROFIT",
            layer,
            rule.rule_id,
            priority,
            reason,
            target_price=take_profit,
            order_type=rule.params.get("orderType"),
            extra_explanation=extra_explanation,
        )
    tighter = take_profit > current if context.position.side == "long" else take_profit < current
    if tighter:
        return _decision(
            spec,
            context,
            "MOVE_TAKE_PROFIT",
            layer,
            rule.rule_id,
            priority,
            reason,
            target_price=take_profit,
            order_type=rule.params.get("orderType"),
            extra_explanation=extra_explanation,
        )
    return None


def _move_take_profit_if_changed(
    spec: ExitEngineSpec,
    context: EEContext,
    rule: EERuleSpec,
    take_profit: float,
    layer: Literal["risk", "profit"],
    priority: int,
    reason: str,
    explanation: dict[str, Any] | None = None,
) -> EEDecision | None:
    current = context.risk.current_take_profit_price
    extra_explanation = {
        "previousTakeProfitPrice": current,
        **(explanation or {}),
    }
    if current is None:
        return _decision(
            spec,
            context,
            "PLACE_TAKE_PROFIT",
            layer,
            rule.rule_id,
            priority,
            reason,
            target_price=take_profit,
            order_type=rule.params.get("orderType"),
            extra_explanation=extra_explanation,
        )
    if abs(take_profit - current) > 1e-12:
        return _decision(
            spec,
            context,
            "MOVE_TAKE_PROFIT",
            layer,
            rule.rule_id,
            priority,
            reason,
            target_price=take_profit,
            order_type=rule.params.get("orderType"),
            extra_explanation=extra_explanation,
        )
    return None


def _enabled_trailing_atr_rule(spec: ExitEngineSpec) -> EERuleSpec | None:
    strategy = spec.strategy_ee_spec
    if strategy is None:
        return None
    return next(
        (
            rule
            for rule in strategy.layers.profit
            if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "trailing_stop.atr"
        ),
        None,
    )


def _trailing_atr_is_activated(context: EEContext, rule: EERuleSpec) -> bool:
    activate = float(rule.params.get("activateAtRR") or 0)
    if activate <= 0:
        return True
    initial_risk = context.risk.initial_risk_points
    return bool(
        initial_risk is not None
        and initial_risk > 0
        and context.state_metrics.mfe_points / initial_risk >= activate
    )


def _has_enabled_trailing_atr(spec: ExitEngineSpec) -> bool:
    return _enabled_trailing_atr_rule(spec) is not None


def trailing_reference_price(context: EEContext, anchor: float, points: float, *, stop: bool) -> float:
    """Apply a fixed distance and round away from the observed price."""
    side = context.position.side
    rounding_side = side if stop else ("short" if side == "long" else "long")
    return normalize_stop_order_price(
        float(Decimal(str(anchor)) + Decimal(str(-points if rounding_side == "long" else points))),
        symbol=context.position.symbol, side=rounding_side,
    )


def _trailing_take_profit(context: EEContext, market: EEMarketSnapshot, points: float,
                         previous: float | None) -> tuple[float | None, bool]:
    target = previous if previous is not None else trailing_reference_price(
        context, context.position.entry_price, points, stop=False,
    )
    # Test the armed price before moving the target. Otherwise every favourable
    # quote would move the target away and a price jump could never take profit.
    if target > 0 and _take_profit_already_crossed(context, market, target):
        return target, True
    candidate = trailing_reference_price(context, market.price, points, stop=False)
    return (candidate if candidate > 0 else target if target > 0 else None), False


def _normalize_stop_price(context: EEContext, price: float) -> float:
    return normalize_stop_order_price(
        price,
        symbol=context.position.symbol,
        side=context.position.side,
    )


def _price_increment_explanation(context: EEContext) -> dict[str, float]:
    increment = resolve_min_price_increment(context.position.symbol)
    if increment is None:
        return {}
    return {"priceIncrement": increment}


def _price_at_profit_points(context: EEContext, profit_points: float) -> float:
    return (
        context.position.entry_price + profit_points
        if context.position.side == "long"
        else context.position.entry_price - profit_points
    )


def _take_profit_already_crossed(context: EEContext, market: EEMarketSnapshot, take_profit: float) -> bool:
    return market.price >= take_profit if context.position.side == "long" else market.price <= take_profit


def _first_positive_float_param(params: dict[str, Any], *keys: str) -> float:
    for key in keys:
        value = params.get(key)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0.0


def _seed_initial_risk(context: EEContext, stop: float, risk_points: float) -> None:
    if context.risk.initial_stop_price is None:
        context.risk.initial_stop_price = stop
    if context.risk.initial_risk_points is None:
        context.risk.initial_risk_points = abs(risk_points)
    if context.risk.initial_risk_points:
        context.risk.current_rr = (
            context.risk.unrealized_pnl_points / context.risk.initial_risk_points
        )


def _decision(
    spec: ExitEngineSpec,
    context: EEContext,
    action_type: str,
    layer: Literal["risk", "profit", "state", "none"],
    rule_id: str | None,
    priority: int,
    reason: str,
    *,
    target_price: float | None = None,
    order_type: str | None = None,
    close_percent: float | None = None,
    extra_explanation: dict[str, Any] | None = None,
) -> EEDecision:
    explanation = {
        "currentPrice": context.position.current_price,
        "entryPrice": context.position.entry_price,
        "currentRR": context.risk.current_rr,
        "initialRiskPoints": context.risk.initial_risk_points,
        "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
        "mfePoints": context.state_metrics.mfe_points,
        "maePoints": context.state_metrics.mae_points,
        "holdingBars": context.state_metrics.holding_bars,
        "holdingSeconds": context.state_metrics.holding_seconds,
        "highWatermark": context.state_metrics.high_watermark,
        "lowWatermark": context.state_metrics.low_watermark,
        "previousStopPrice": context.risk.current_stop_price,
        "previousTakeProfitPrice": context.risk.current_take_profit_price,
    }
    if extra_explanation:
        explanation.update(extra_explanation)
    return EEDecision(
        eeId=spec.ee_spec_id,
        contextId=context.context_id,
        action=EEAction(type=action_type, reason=reason, targetPrice=target_price, orderType=order_type, quantity=context.position.quantity, closePercent=close_percent),
        source=EEDecisionSource(layer=layer, ruleId=rule_id, priority=priority),
        explanation=explanation,
        safety={"monotonicStopValidated": True, "riskLayerOverridden": False, "duplicateAction": False},
    )


def _post_update_context(context: EEContext, decision: EEDecision) -> None:
    if decision.action.target_price is not None and decision.action.type in {"PLACE_STOP", "MOVE_STOP"}:
        context.risk.current_stop_price = decision.action.target_price
        context.risk.current_stop_rule_id = decision.source.rule_id
    if decision.action.target_price is not None and decision.action.type in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
        context.risk.current_take_profit_price = decision.action.target_price
    if decision.source.rule_id and decision.action.type in {"PLACE_STOP", "MOVE_STOP"}:
        context.orders[f"{decision.source.rule_id}:lastProtectionAction"] = "stop"
    elif decision.source.rule_id and decision.action.type in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
        context.orders[f"{decision.source.rule_id}:lastProtectionAction"] = "take_profit"
    if decision.source.rule_id:
        context.triggered_rules[decision.source.rule_id] = {"triggered": True, "triggeredAt": decision.timestamp}
        if decision.action.type == "PARTIAL_EXIT" and decision.action.reason == "partial_take_profit":
            at_rr = decision.explanation.get("atRR")
            if at_rr is not None:
                context.triggered_rules[f"{decision.source.rule_id}:{float(at_rr)}"] = {
                    "triggered": True, "triggeredAt": decision.timestamp,
                }
    if decision.action.type == "FREEZE_EE":
        context.state = "FROZEN"
    elif decision.action.type == "EXIT_POSITION":
        context.state = "EXIT_PENDING"
    elif context.risk.current_rr >= 1.5:
        context.state = "TRAILING"
    elif context.risk.current_rr >= 1.0:
        context.state = "PROTECTED"
    else:
        context.state = "ACTIVE"

