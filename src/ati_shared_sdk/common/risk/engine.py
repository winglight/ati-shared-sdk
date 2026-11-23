"""Risk evaluation engine orchestrating rule checks."""

from __future__ import annotations

import logging
import math
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from ati_shared_sdk.common.orders import OrderSide
from .config import RiskEngineSettings
from .models import (
    AtrTrailingConfig,
    LossLimit,
    PositionLimit,
    RiskAction,
    RiskActionType,
    RiskEvent,
    RiskRule,
    RiskEventLevel,
    _match_rule_symbol,
)

__all__ = [
    "OrderEvaluationContext",
    "PositionRiskContext",
    "RiskDecision",
    "RiskPositionExecutionPolicy",
    "RiskEngine",
]

logger = logging.getLogger(__name__)

TRAILING_TRIGGER_TOLERANCE = 0.5
FORCED_REDUCTION_TARGET_RATIO = 0.5


@dataclass(slots=True)
class OrderEvaluationContext:
    """Context required to evaluate an order request."""

    symbol: str
    side: OrderSide
    quantity: float
    current_position: float = 0.0
    account_equity: float | None = None
    adx: float | None = None
    atr_ratio: float | None = None
    bullish_fractal_count: int | None = None
    bearish_fractal_count: int | None = None


@dataclass(frozen=True, slots=True)
class RiskPositionExecutionPolicy:
    """A runtime-resolved account override, not a caller-supplied risk input."""

    trailing_cooldown_seconds: float
    exit_cooldown_seconds: float
    default_reduce_fraction: float


@dataclass(slots=True)
class PositionRiskContext:
    """Snapshot used for position level checks."""

    symbol: str
    quantity: float
    avg_cost: float
    market_price: float | None = None
    market_open: float | None = None
    market_volume: float | None = None
    market_average_volume: float | None = None
    market_high: float | None = None
    market_low: float | None = None
    market_timestamp: datetime | None = None
    # Boundaries of the completed bar that supplied ``market_high``/``market_low``.
    # A bar can straddle the position entry, so its OHLC extremes are not
    # necessarily reachable during the position lifetime.
    market_bar_start: datetime | None = None
    market_bar_end: datetime | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    account_equity: float | None = None
    atr_value: float | None = None
    daily_atr: float | None = None
    adx: float | None = None
    atr_ratio: float | None = None
    bullish_fractal_count: int | None = None
    bearish_fractal_count: int | None = None
    session_progress: float | None = None
    account: str | None = None
    local_symbol: str | None = None
    contract_id: int | None = None
    position_opened_at: datetime | None = None
    # Orders' native surviving-lot projection, assigned by the live adapter.
    position_owner_id: str | None = None
    position_owner_name: str | None = None
    position_workflow_id: str | None = None
    position_spec_hash: str | None = None
    position_lifecycle_id: str | None = None
    position_entry_links: tuple[Mapping[str, Any], ...] = ()
    market_timeframe: str | None = None
    is_bar_close: bool = False
    confirmed_timeframes: tuple[str, ...] = ()
    signal_action: str | None = None
    signal_side: str | None = None
    signal_route_key: str | None = None
    signal_route_episode_id: str | None = None
    owner_route_key: str | None = None
    entry_route_episode_id: str | None = None
    signal_batch_id: str | None = None
    signal_spec_key: tuple[str, str, str] | None = None
    execution_policy: RiskPositionExecutionPolicy | None = None
    execution_scope: str | None = None
    # Exact runtime-evidenced account, instrument and position lifetime.
    execution_identity: tuple[str, str, str] | None = None
    # Native lifecycle proof is independent from a verified logical policy binding.
    execution_native_identity: tuple[str, str, str] | None = None


@dataclass(slots=True)
class RiskDecision:
    """Result of evaluating an order request."""

    permitted: bool
    reason: str | None = None
    events: Sequence[RiskEvent] = ()


@dataclass(slots=True)
class _RuleState:
    """Mutable runtime state tracked per rule."""

    peak_price: float | None = None
    trough_price: float | None = None
    last_position_sign: int = 0
    cooldown_until: datetime | None = None
    exit_cooldown_until: datetime | None = None
    last_position_timestamp: datetime | None = None
    last_position_quantity: float = 0.0
    last_avg_cost: float | None = None
    missing_loss_limit_warned: bool = False
    trailing_stop_price: float | None = None
    trailing_take_profit_price: float | None = None
    stop_floor: float | None = None
    stop_ceiling: float | None = None
    trailing_stop_has_trailed: bool = False
    trailing_stop_last_update_price: float | None = None
    forced_reduction_triggered: bool = False

    def reset(self) -> None:
        self.peak_price = None
        self.trough_price = None
        self.last_position_sign = 0
        self.cooldown_until = None
        self.exit_cooldown_until = None
        self.last_position_timestamp = None
        self.last_position_quantity = 0.0
        self.last_avg_cost = None
        self.missing_loss_limit_warned = False
        self.trailing_stop_price = None
        self.trailing_take_profit_price = None
        self.stop_floor = None
        self.stop_ceiling = None
        self.trailing_stop_has_trailed = False
        self.trailing_stop_last_update_price = None
        self.forced_reduction_triggered = False


class RiskEngine:
    """Evaluate orders and positions against configured risk rules."""

    def __init__(self, settings: RiskEngineSettings | None = None) -> None:
        self.settings = settings or RiskEngineSettings()
        self._position_epsilon = max(self.settings.position_epsilon, 0.0)
        self._rules: dict[str, RiskRule] = {}
        self._state: dict[str, _RuleState] = {}
        self._account_state: dict[tuple[tuple[str, str, str], str], _RuleState] = {}
        self._legacy_state_owners: dict[str, tuple[str, str, str] | None] = {}
        self._legacy_native_origins: dict[str, tuple[str, str, str] | None] = {}
        self._account_native_index: dict[tuple[tuple[str, str, str], str], tuple[tuple[str, str, str], str]] = {}

    def list_rules(self) -> Sequence[RiskRule]:
        return tuple(self._rules.values())

    def get_rule(self, rule_id: str) -> RiskRule | None:
        """Return a rule by its identifier if present."""

        return self._rules.get(rule_id)

    def snapshot_rule_state(
        self, rule_id: str, *, execution_identity: tuple[str, str, str] | None = None,
    ) -> Mapping[str, float | bool | None]:
        state = self._account_state.get((execution_identity, rule_id)) if execution_identity else None
        if state is None and (execution_identity is None or self._legacy_state_owners.get(rule_id) == execution_identity):
            state = self._state.get(rule_id)
        return self._snapshot_position_state(state)

    @staticmethod
    def _snapshot_position_state(state: _RuleState | None) -> Mapping[str, float | bool | None]:
        if state is None:
            return {
                "peak_price": None,
                "trough_price": None,
                "trailing_stop_price": None,
                "trailing_take_profit_price": None,
                "stop_floor": None,
                "stop_ceiling": None,
                "trailing_stop_has_trailed": None,
                "trailing_stop_last_update_price": None,
            }
        return {
            "peak_price": state.peak_price,
            "trough_price": state.trough_price,
            "trailing_stop_price": state.trailing_stop_price,
            "trailing_take_profit_price": state.trailing_take_profit_price,
            "stop_floor": state.stop_floor,
            "stop_ceiling": state.stop_ceiling,
            "trailing_stop_has_trailed": state.trailing_stop_has_trailed,
            "trailing_stop_last_update_price": state.trailing_stop_last_update_price,
        }

    def resolve_atr_multiplier(self, rule: RiskRule) -> float | None:
        return self._resolve_atr_multiplier(rule)

    def upsert_rule(self, rule: RiskRule) -> None:
        self._rules[rule.id] = rule
        self._state.setdefault(rule.id, _RuleState())

    def replace_rules(self, rules: Sequence[RiskRule]) -> None:
        """Replace the managed rule set with ``rules`` and reset state."""

        new_rules: dict[str, RiskRule] = {}
        new_state: dict[str, _RuleState] = {}
        for rule in rules:
            new_rules[rule.id] = rule
            state = self._state.get(rule.id, _RuleState())
            state.reset()
            new_state[rule.id] = state
        self._rules = new_rules
        self._state = new_state
        self._account_state.clear()
        self._legacy_state_owners.clear()
        self._legacy_native_origins.clear()
        self._account_native_index.clear()

    def remove_rule(self, rule_id: str) -> None:
        self._rules.pop(rule_id, None)
        self._state.pop(rule_id, None)
        self._legacy_state_owners.pop(rule_id, None)
        self._legacy_native_origins.pop(rule_id, None)
        for key in tuple(self._account_state):
            if key[1] == rule_id:
                self._account_state.pop(key, None)
        for key in tuple(self._account_native_index):
            if key[1] == rule_id:
                self._account_native_index.pop(key, None)

    def evaluate_order(self, context: OrderEvaluationContext) -> RiskDecision:
        events: list[RiskEvent] = []
        for rule in self._iter_rules(context.symbol):
            event = self._check_order_rule(rule, context)
            if event:
                events.append(event)
        if events:
            reason = "; ".join(event.message for event in events)
            return RiskDecision(permitted=False, reason=reason, events=tuple(events))
        return RiskDecision(permitted=True)

    def evaluate_position(
        self,
        context: PositionRiskContext,
        *,
        excluded_rule_ids: Iterable[str] = (),
    ) -> Sequence[RiskEvent]:
        excluded = {str(rule_id) for rule_id in excluded_rule_ids}
        events: list[RiskEvent] = []
        for rule in self._iter_rules(context.symbol):
            if rule.id in excluded:
                continue
            current = context
            identity = context.execution_identity
            legacy = self._state.get(rule.id)
            if context.execution_policy is not None and (
                identity is None or (
                    (identity, rule.id) not in self._account_state
                    and legacy is not None and legacy.last_position_sign
                    and self._legacy_state_owners.get(rule.id) is None
                    and self._legacy_native_origins.get(rule.id) is None
                )
            ):
                # If protection already exists but its provenance was never proven,
                # defer the optional override. It must neither replace the stop
                # nor claim it on behalf of a newly identified account.
                current = replace(context, execution_policy=None)
            events.extend(self._check_position_rule(rule, current))
        return tuple(events)

    def preview_atr_trailing_state(
        self, rule: RiskRule, context: PositionRiskContext, *, update_state: bool = True,
    ) -> Mapping[str, float | bool | None]:
        """Project ATR state; report callers can avoid changing protection state."""

        price = context.market_price
        atr_value = self._resolve_atr_value(context)
        if price is None or atr_value is None or atr_value <= 0:
            return self.snapshot_rule_state(rule.id, execution_identity=context.execution_identity)
        multiplier = self._resolve_atr_multiplier(rule)
        if multiplier is None or multiplier <= 0:
            return self.snapshot_rule_state(rule.id, execution_identity=context.execution_identity)

        state = self._prepare_position_state(rule.id, context, now=datetime.now(timezone.utc), update_state=update_state)
        quantity = context.quantity
        threshold = atr_value * multiplier
        take_profit_multiplier = self._resolve_atr_take_profit_multiplier(rule)
        take_profit_threshold = (
            atr_value * take_profit_multiplier
            if take_profit_multiplier is not None and take_profit_multiplier > 0
            else None
        )

        if quantity > 0:
            if state.peak_price is None or price > state.peak_price:
                state.peak_price = price
            peak = state.peak_price or price
            entry_stop_price = context.avg_cost - threshold
            candidate_stop = max(entry_stop_price, peak - threshold)
            state.trailing_stop_price = (
                candidate_stop
                if state.trailing_stop_price is None
                else max(state.trailing_stop_price, candidate_stop)
            )
            if take_profit_threshold is not None:
                state.trailing_take_profit_price = price + take_profit_threshold
        elif quantity < 0:
            if state.trough_price is None or price < state.trough_price:
                state.trough_price = price
            trough = state.trough_price or price
            entry_stop_price = context.avg_cost + threshold
            candidate_stop = min(entry_stop_price, trough + threshold)
            state.trailing_stop_price = (
                candidate_stop
                if state.trailing_stop_price is None
                else min(state.trailing_stop_price, candidate_stop)
            )
            if take_profit_threshold is not None:
                state.trailing_take_profit_price = price - take_profit_threshold

        return self._snapshot_position_state(state)

    def iter_rules_for_symbol(self, symbol: str) -> Iterable[RiskRule]:
        return self._iter_rules(symbol)

    def _iter_rules(self, symbol: str) -> Iterable[RiskRule]:
        settings = self.settings
        match_by_root = getattr(settings, "match_by_root_symbol", True)
        support_wildcard = getattr(settings, "support_wildcard", True)
        target = (symbol or "").upper()
        for rule in self._rules.values():
            if not rule.enabled:
                continue
            if (rule.rule_type or "").strip().lower() == "exit_template":
                continue
            matched, reason = _match_rule_symbol(
                rule.symbol,
                target,
                match_by_root_symbol=match_by_root,
                support_wildcard=support_wildcard,
            )
            if not matched:
                continue
            if reason == "wildcard":
                logger.debug(
                    "Rule matched by wildcard | rule_id=%s symbol=%s pattern=%s",
                    rule.id,
                    symbol,
                    rule.symbol,
                )
            elif reason == "root":
                logger.debug(
                    "Rule matched by root | rule_id=%s symbol=%s rule_symbol=%s",
                    rule.id,
                    symbol,
                    rule.symbol,
                )
            yield rule

    def _check_order_rule(
        self, rule: RiskRule, context: OrderEvaluationContext
    ) -> RiskEvent | None:
        limit = rule.position_limit
        if limit is not None:
            projected = self._project_position(context)
            max_net = limit.max_net
            epsilon = self._position_epsilon
            if max_net is not None and abs(projected) > max_net + epsilon:
                return self._build_order_event(
                    rule,
                    context,
                    f"Projected position {projected:.2f} exceeds net limit {max_net:.2f}",
                )
            if context.side is OrderSide.BUY:
                if limit.max_long is not None and projected > limit.max_long + epsilon:
                    return self._build_order_event(
                        rule,
                        context,
                        f"Projected long position {projected:.2f} exceeds max long {limit.max_long:.2f}",
                    )
            else:
                if (
                    limit.max_short is not None
                    and projected < -abs(limit.max_short) - epsilon
                ):
                    return self._build_order_event(
                        rule,
                        context,
                        f"Projected short position {projected:.2f} breaches max short {-abs(limit.max_short):.2f}",
                    )
        indicator_events = self._check_indicator_thresholds(
            rule,
            symbol=context.symbol,
            adx=context.adx,
            atr_ratio=context.atr_ratio,
            bullish_fractals=context.bullish_fractal_count,
            bearish_fractals=context.bearish_fractal_count,
            direction=1 if context.side is OrderSide.BUY else -1,
            side=context.side,
            quantity=context.quantity,
        )
        return indicator_events[0] if indicator_events else None

    def _build_order_event(
        self,
        rule: RiskRule,
        context: OrderEvaluationContext,
        message: str,
    ) -> RiskEvent:
        now = datetime.now(timezone.utc)
        action = RiskAction(
            action=RiskActionType.BLOCK_ORDER,
            symbol=context.symbol,
            side=context.side,
            quantity=context.quantity,
            description="Block order to maintain position limits",
        )
        metrics = {
            "current_position": context.current_position,
            "requested_quantity": context.quantity,
            "projected_position": self._project_position(context),
        }
        return RiskEvent(
            rule_id=rule.id,
            symbol=context.symbol,
            message=message,
            level=self.settings.violation_event_level,
            created_at=now,
            metrics=metrics,
            actions=(action,),
        )

    def _build_indicator_block_event(
        self,
        rule: RiskRule,
        *,
        symbol: str,
        message: str,
        metrics: Mapping[str, float | int | str | None],
        now: datetime,
        side: OrderSide | None = None,
        quantity: float | None = None,
    ) -> RiskEvent:
        action = RiskAction(
            action=RiskActionType.BLOCK_ORDER,
            symbol=symbol,
            side=side,
            quantity=quantity,
            description=message,
        )
        return RiskEvent(
            rule_id=rule.id,
            symbol=symbol,
            message=message,
            level=self.settings.violation_event_level,
            created_at=now,
            metrics=metrics,
            actions=(action,),
        )

    def _check_indicator_thresholds(
        self,
        rule: RiskRule,
        *,
        symbol: str,
        adx: float | None,
        atr_ratio: float | None,
        bullish_fractals: int | None,
        bearish_fractals: int | None,
        direction: int | None = None,
        side: OrderSide | None = None,
        quantity: float | None = None,
        now: datetime | None = None,
    ) -> Sequence[RiskEvent]:
        checks: list[RiskEvent] = []
        now = now or datetime.now(timezone.utc)
        direction_label: str | None = None
        if direction is not None:
            direction_label = "long" if direction >= 0 else "short"

        if rule.min_adx is not None and adx is not None and adx < rule.min_adx:
            message = f"ADX {adx:.2f} below minimum threshold {rule.min_adx:.2f}"
            metrics = {"adx": adx, "min_adx": rule.min_adx}
            if direction_label:
                metrics["exposure"] = direction_label
            checks.append(
                self._build_indicator_block_event(
                    rule,
                    symbol=symbol,
                    message=message,
                    metrics=metrics,
                    now=now,
                    side=side,
                    quantity=quantity,
                )
            )

        if rule.max_adx is not None and adx is not None and adx > rule.max_adx:
            message = f"ADX {adx:.2f} exceeds maximum threshold {rule.max_adx:.2f}"
            metrics = {"adx": adx, "max_adx": rule.max_adx}
            if direction_label:
                metrics["exposure"] = direction_label
            checks.append(
                self._build_indicator_block_event(
                    rule,
                    symbol=symbol,
                    message=message,
                    metrics=metrics,
                    now=now,
                    side=side,
                    quantity=quantity,
                )
            )

        if rule.min_atr_ratio is not None and atr_ratio is not None:
            if atr_ratio < rule.min_atr_ratio:
                message = (
                    f"ATR ratio {atr_ratio:.2f} below minimum threshold "
                    f"{rule.min_atr_ratio:.2f}"
                )
                metrics = {"atr_ratio": atr_ratio, "min_atr_ratio": rule.min_atr_ratio}
                if direction_label:
                    metrics["exposure"] = direction_label
                checks.append(
                    self._build_indicator_block_event(
                        rule,
                        symbol=symbol,
                        message=message,
                        metrics=metrics,
                        now=now,
                        side=side,
                        quantity=quantity,
                    )
                )

        if rule.max_atr_ratio is not None and atr_ratio is not None:
            if atr_ratio > rule.max_atr_ratio:
                message = (
                    f"ATR ratio {atr_ratio:.2f} exceeds maximum threshold "
                    f"{rule.max_atr_ratio:.2f}"
                )
                metrics = {"atr_ratio": atr_ratio, "max_atr_ratio": rule.max_atr_ratio}
                if direction_label:
                    metrics["exposure"] = direction_label
                checks.append(
                    self._build_indicator_block_event(
                        rule,
                        symbol=symbol,
                        message=message,
                        metrics=metrics,
                        now=now,
                        side=side,
                        quantity=quantity,
                    )
                )

        if rule.max_bearish_fractals is not None and bearish_fractals is not None:
            should_check = direction is None or direction >= 0
            if should_check and bearish_fractals > rule.max_bearish_fractals:
                message = (
                    "Bearish fractal count"
                    f" {bearish_fractals} exceeds maximum {rule.max_bearish_fractals}"
                )
                if direction_label:
                    message += f" for {direction_label} exposure"
                metrics: dict[str, float | int | str | None] = {
                    "bearish_fractal_count": bearish_fractals,
                    "max_bearish_fractals": rule.max_bearish_fractals,
                }
                if direction_label:
                    metrics["exposure"] = direction_label
                checks.append(
                    self._build_indicator_block_event(
                        rule,
                        symbol=symbol,
                        message=message,
                        metrics=metrics,
                        now=now,
                        side=side,
                        quantity=quantity,
                    )
                )

        if rule.max_bullish_fractals is not None and bullish_fractals is not None:
            should_check = direction is None or direction <= 0
            if should_check and bullish_fractals > rule.max_bullish_fractals:
                message = (
                    "Bullish fractal count"
                    f" {bullish_fractals} exceeds maximum {rule.max_bullish_fractals}"
                )
                if direction_label:
                    message += f" for {direction_label} exposure"
                metrics = {
                    "bullish_fractal_count": bullish_fractals,
                    "max_bullish_fractals": rule.max_bullish_fractals,
                }
                if direction_label:
                    metrics["exposure"] = direction_label
                checks.append(
                    self._build_indicator_block_event(
                        rule,
                        symbol=symbol,
                        message=message,
                        metrics=metrics,
                        now=now,
                        side=side,
                        quantity=quantity,
                    )
                )

        return tuple(checks)

    def _check_position_rule(
        self, rule: RiskRule, context: PositionRiskContext
    ) -> Sequence[RiskEvent]:
        now = datetime.now(timezone.utc)
        state = self._prepare_position_state(rule.id, context, now=now)
        quantity = context.quantity
        events: list[RiskEvent] = []

        if math.isclose(quantity, 0.0, abs_tol=self._position_epsilon):
            return ()
        sign = 1 if quantity > 0 else -1

        indicator_events = self._check_indicator_thresholds(
            rule,
            symbol=context.symbol,
            adx=context.adx,
            atr_ratio=context.atr_ratio,
            bullish_fractals=context.bullish_fractal_count,
            bearish_fractals=context.bearish_fractal_count,
            direction=sign,
            now=now,
        )
        events.extend(indicator_events)

        exit_cooldown_until = state.exit_cooldown_until
        if exit_cooldown_until is not None and now < exit_cooldown_until:
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Exit cooldown active | rule=%s symbol=%s until=%s",
                    rule.id,
                    context.symbol,
                    exit_cooldown_until.isoformat(),
                )
            return ()

        if (
            rule.max_time_span is not None
            and state.last_position_timestamp is not None
        ):
            max_minutes = max(rule.max_time_span, 0)
            limit = timedelta(minutes=max_minutes)
            duration = now - state.last_position_timestamp
            if duration >= limit:
                duration_minutes = duration.total_seconds() / 60.0
                message = (
                    f"Position held for {duration_minutes:.1f} minutes exceeds time limit "
                    f"{max_minutes} minutes"
                )
                event = self._build_close_event(
                    rule,
                    context,
                    now,
                    message,
                )
                if event is not None:
                    events.append(event)

        rule_type = (rule.rule_type or "fixed").lower()
        exit_config = None
        exit_mode = None
        if rule_type == "strategy_exit":
            exit_config = self._extract_strategy_exit_config(rule.notes)
            if exit_config:
                exit_mode = self._to_text(exit_config.get("exit_mode"))
        is_atr_trailing = rule_type == "atr_trailing" or exit_mode == "trail_atr"
        is_trailing_rule = (
            rule_type in {"trailing", "atr_trailing"}
            or rule.trailing_stop is not None
            or exit_mode == "trail_atr"
        )

        if rule.position_limit is not None:
            events.extend(
                self._check_position_limits(rule, context, rule.position_limit, now)
            )
        loss_limit_config = rule.loss_limit
        has_loss_limit = (
            loss_limit_config is not None
            and (
                (loss_limit_config.max_unrealized is not None
                 and loss_limit_config.max_unrealized > 0)
                or (
                    loss_limit_config.max_unrealized_pct is not None
                    and loss_limit_config.max_unrealized_pct > 0
                )
            )
        )
        should_check_trailing = is_trailing_rule
        if is_trailing_rule and not has_loss_limit and not is_atr_trailing:
            if not state.missing_loss_limit_warned:
                logger.warning(
                    "Trailing risk rule %s is missing a positive loss_limit; trailing stop disabled",
                    rule.id,
                )
                state.missing_loss_limit_warned = True
        else:
            state.missing_loss_limit_warned = False
        if rule.loss_limit is not None:
            event = self._check_loss_limit(rule, context, rule.loss_limit, now)
            if event:
                events.append(event)
        static_exit_configured = any(
            value is not None
            for value in (
                rule.stop_loss_offset,
                rule.take_profit_offset,
                rule.stop_loss_price,
                rule.take_profit_price,
            )
        )
        if static_exit_configured and exit_mode != "trail_atr":
            event = self._check_static_exits(rule, context, state, now)
            if event:
                events.append(event)

        atr_checked = False
        if should_check_trailing and is_atr_trailing:
            atr_events, atr_checked = self._check_atr_trailing_stop(rule, context, state, now)
            events.extend(atr_events)
            if not atr_checked and rule.trailing_stop is not None:
                events.extend(self._check_trailing_stop(rule, context, state, now))
        elif should_check_trailing and is_trailing_rule:
            events.extend(self._check_trailing_stop(rule, context, state, now))

        if static_exit_configured and exit_mode == "trail_atr" and not atr_checked:
            event = self._check_static_exits(rule, context, state, now)
            if event:
                events.append(event)

        if events:
            close_triggered = any(
                any(action.action is RiskActionType.CLOSE_POSITION for action in event.actions)
                for event in events
            )
            if close_triggered:
                cooldown = max((context.execution_policy or self.settings).exit_cooldown_seconds, 0.0)
                if cooldown > 0:
                    state.exit_cooldown_until = now + timedelta(seconds=cooldown)
        return tuple(events)

    def _check_position_limits(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        limit: PositionLimit,
        now: datetime,
    ) -> Sequence[RiskEvent]:
        events: list[RiskEvent] = []
        quantity = context.quantity
        abs_quantity = abs(quantity)
        epsilon = self._position_epsilon
        if limit.max_net is not None and abs_quantity > limit.max_net + epsilon:
            event = self._build_reduce_event(
                rule,
                context,
                now,
                message=(
                    f"Position {quantity:.2f} breaches net limit {limit.max_net:.2f}"
                ),
                reduce_to=math.copysign(limit.max_net, quantity),
            )
            if event is not None:
                events.append(event)
        if (
            quantity > 0
            and limit.max_long is not None
            and quantity > limit.max_long + epsilon
        ):
            event = self._build_reduce_event(
                rule,
                context,
                now,
                message=(
                    f"Long position {quantity:.2f} exceeds limit {limit.max_long:.2f}"
                ),
                reduce_to=limit.max_long,
            )
            if event is not None:
                events.append(event)
        if (
            quantity < 0
            and limit.max_short is not None
            and abs_quantity > abs(limit.max_short) + epsilon
        ):
            event = self._build_reduce_event(
                rule,
                context,
                now,
                message=(
                    f"Short position {quantity:.2f} exceeds limit {-abs(limit.max_short):.2f}"
                ),
                reduce_to=-abs(limit.max_short),
            )
            if event is not None:
                events.append(event)
        return events

    def _check_loss_limit(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        limit: LossLimit,
        now: datetime,
    ) -> RiskEvent | None:
        unrealized = self._unrealized_pnl(context)
        if unrealized is None:
            return None
        loss = -unrealized if unrealized < 0 else 0.0
        if limit.max_unrealized is not None and loss >= limit.max_unrealized - 1e-9:
            event = self._build_close_event(
                rule,
                context,
                now,
                f"Unrealized loss {loss:.2f} breaches limit {limit.max_unrealized:.2f}",
            )
            if event is not None:
                return event
        if limit.max_unrealized_pct is not None:
            notional = abs(context.avg_cost * context.quantity)
            if notional > 1e-9:
                loss_pct = loss / notional
                if loss_pct >= limit.max_unrealized_pct - 1e-9:
                    pct = loss_pct * 100
                    limit_pct = limit.max_unrealized_pct * 100
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        f"Loss {pct:.2f}% breaches limit {limit_pct:.2f}%",
                    )
                    if event is not None:
                        return event
        return None

    def _check_static_exits(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        state: _RuleState,
        now: datetime,
    ) -> RiskEvent | None:
        price = context.market_price
        if price is None:
            return None
        logger.info(
            "Static exits evaluation | rule=%s symbol=%s price=%s avg_cost=%s quantity=%s",
            rule.id,
            context.symbol,
            price,
            context.avg_cost,
            context.quantity,
        )
        offset_loss = rule.stop_loss_offset
        offset_profit = rule.take_profit_offset
        stop_loss_price = rule.stop_loss_price
        take_profit_price = rule.take_profit_price
        quantity = context.quantity
        exit_mode = None
        stop_loss_mode = None
        take_profit_mode = None
        if (rule.rule_type or "").strip().lower() == "strategy_exit":
            config = self._extract_strategy_exit_config(rule.notes)
            if config:
                exit_mode = self._to_text(config.get("exit_mode"))
                stop_loss_mode = self._to_text(config.get("stop_loss_mode"))
                take_profit_mode = self._to_text(config.get("take_profit_mode"))
                if stop_loss_mode == "fixed_price":
                    stop_loss_price = self._coerce_float(config.get("stop_loss_price")) or stop_loss_price
                    offset_loss = None
                elif stop_loss_mode in {"offset", "atr"}:
                    offset_loss = self._coerce_float(config.get("stop_loss_offset")) or offset_loss
                    stop_loss_price = None
                else:
                    stop_loss_price = None
                if take_profit_mode == "fixed_price":
                    take_profit_price = self._coerce_float(config.get("take_profit_price")) or take_profit_price
                    offset_profit = None
                elif take_profit_mode in {"offset", "atr"}:
                    offset_profit = self._coerce_float(config.get("take_profit_offset")) or offset_profit
                    take_profit_price = None
                elif take_profit_mode == "rr":
                    take_profit_price = None
                    rr = self._coerce_float(config.get("take_profit_offset"))
                    stop_distance = None
                    if offset_loss is not None:
                        stop_distance = abs(float(offset_loss))
                    elif stop_loss_price is not None:
                        stop_distance = abs(float(context.avg_cost) - float(stop_loss_price))
                    if rr is not None and rr > 0 and stop_distance is not None and stop_distance > 0:
                        direction = 1.0 if quantity > 0 else -1.0
                        take_profit_price = float(context.avg_cost) + direction * stop_distance * rr
                        # For RR mode, TP should be derived from risk distance and RR multiplier,
                        # not interpreted as a raw absolute offset.
                        offset_profit = None
                else:
                    take_profit_price = None
        atr_value = self._resolve_atr_value(context)
        if exit_mode == "atr" or (exit_mode == "trail_atr" and atr_value is not None):
            stop_loss_mode = "atr"
            take_profit_mode = "atr"
        if stop_loss_mode == "atr":
            multiplier = self._coerce_positive(offset_loss)
            offset_loss = multiplier * atr_value if multiplier is not None and atr_value is not None else None
        if take_profit_mode == "atr":
            multiplier = self._coerce_positive(offset_profit)
            offset_profit = multiplier * atr_value if multiplier is not None and atr_value is not None else None
        tolerance = 1e-9
        try:
            logger.info(
                "Static exits config | rule=%s symbol=%s sl_offset=%s tp_offset=%s sl_price=%s tp_price=%s exit_mode=%s sl_mode=%s tp_mode=%s",
                rule.id,
                context.symbol,
                offset_loss,
                offset_profit,
                stop_loss_price,
                take_profit_price,
                exit_mode,
                stop_loss_mode,
                take_profit_mode,
            )
        except Exception:
            pass
        dynamic_take_offset, dynamic_reduce_offset = self._resolve_dynamic_profit_offsets(
            rule, context
        )
        dynamic_take_price = None
        dynamic_reduce_price = None
        if dynamic_take_offset is not None:
            dynamic_take_price = self._apply_directional_offset(
                context.avg_cost, dynamic_take_offset, quantity
            )
        if (
            dynamic_reduce_offset is not None
            and not state.forced_reduction_triggered
        ):
            dynamic_reduce_price = self._apply_directional_offset(
                context.avg_cost, dynamic_reduce_offset, quantity
            )

        session_progress = self._clamp_session_progress(context.session_progress)
        base_metrics = {
            "daily_atr": context.daily_atr,
            "dynamic_take_profit_offset": dynamic_take_offset,
            "dynamic_forced_reduction_offset": dynamic_reduce_offset,
            "session_progress": session_progress,
        }

        if quantity > 0:
            stop_candidates: list[float] = []
            stop_from_offset = self._apply_stop_offset(
                context.avg_cost, offset_loss, quantity
            )
            if stop_from_offset is not None:
                stop_candidates.append(stop_from_offset)
            if stop_loss_price is not None:
                if stop_loss_price <= context.avg_cost + tolerance:
                    stop_candidates.append(stop_loss_price)
                else:
                    logger.warning(
                        "Ignoring inverted stop-loss price for long position | rule=%s symbol=%s avg_cost=%s stop_loss_price=%s",
                        rule.id,
                        context.symbol,
                        context.avg_cost,
                        stop_loss_price,
                    )
            if stop_candidates:
                threshold = max(stop_candidates)
                triggered = price <= threshold + tolerance
                logger.info(
                    "Static stop-loss check | rule=%s symbol=%s side=long price=%s threshold=%s comparator='<=', candidates=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    threshold,
                    stop_candidates,
                    triggered,
                )
                if triggered:
                    difference = max(threshold - price, 0.0)
                    message = (
                        f"Price {price:.2f} reached stop-loss price {threshold:.2f}"
                        if stop_loss_price is not None
                        and math.isclose(threshold, stop_loss_price, rel_tol=1e-9, abs_tol=1e-9)
                        else f"Price {price:.2f} fell {difference:.2f} below stop threshold {threshold:.2f}"
                    )
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        message,
                        extra_metrics={**base_metrics, "stop_threshold": threshold},
                    )
                    if event is not None:
                        return event
            profit_candidates: list[float] = []
            reduction_candidates: list[float] = []
            profit_from_offset = self._apply_take_profit_offset(
                context.avg_cost, offset_profit, quantity
            )
            if profit_from_offset is not None:
                profit_candidates.append(profit_from_offset)
            if take_profit_price is not None:
                if take_profit_price + tolerance >= context.avg_cost:
                    profit_candidates.append(take_profit_price)
                else:
                    logger.warning(
                        "Ignoring inverted take-profit price for long position | rule=%s symbol=%s avg_cost=%s take_profit_price=%s",
                        rule.id,
                        context.symbol,
                        context.avg_cost,
                        take_profit_price,
                    )
            if dynamic_take_price is not None:
                profit_candidates.append(dynamic_take_price)
            if dynamic_reduce_price is not None:
                reduction_candidates.append(dynamic_reduce_price)
            if profit_candidates:
                threshold = min(profit_candidates)
                triggered = price >= threshold - tolerance
                logger.info(
                    "Static take-profit check | rule=%s symbol=%s side=long price=%s threshold=%s comparator='>=', candidates=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    threshold,
                    profit_candidates,
                    triggered,
                )
                if triggered:
                    difference = max(price - threshold, 0.0)
                    is_dynamic = (
                        dynamic_take_price is not None
                        and math.isclose(
                            threshold,
                            dynamic_take_price,
                            rel_tol=1e-9,
                            abs_tol=1e-9,
                        )
                    )
                    if take_profit_price is not None and math.isclose(
                        threshold, take_profit_price, rel_tol=1e-9, abs_tol=1e-9
                    ):
                        message = (
                            f"Price {price:.2f} reached take-profit price {threshold:.2f}"
                        )
                    elif is_dynamic:
                        message = (
                            f"Price {price:.2f} reached dynamic take-profit level {threshold:.2f}"
                        )
                    else:
                        message = (
                            f"Price {price:.2f} gained {difference:.2f} above take-profit threshold {threshold:.2f}"
                        )
                    metrics = {
                        **base_metrics,
                        "take_profit_threshold": threshold,
                    }
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        message,
                        level=self.settings.warning_event_level,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        return event
            if (
                reduction_candidates
                and not state.forced_reduction_triggered
            ):
                threshold = min(reduction_candidates)
                triggered = price > threshold + tolerance
                logger.info(
                    "Static forced-reduction check | rule=%s symbol=%s side=long price=%s threshold=%s comparator='>=', candidates=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    threshold,
                    reduction_candidates,
                    triggered,
                )
                if triggered:
                    target_position = quantity * FORCED_REDUCTION_TARGET_RATIO
                    message = (
                        f"Price {price:.2f} reached dynamic forced reduction level {threshold:.2f}"
                        if dynamic_reduce_price is not None
                        and math.isclose(
                            threshold,
                            dynamic_reduce_price,
                            rel_tol=1e-9,
                            abs_tol=1e-9,
                        )
                        else f"Price {price:.2f} reached forced reduction threshold {threshold:.2f}"
                    )
                    metrics = {
                        **base_metrics,
                        "forced_reduction_threshold": threshold,
                    }
                    event = self._build_reduce_event(
                        rule,
                        context,
                        now,
                        message=message,
                        reduce_to=target_position,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        state.forced_reduction_triggered = True
                        return event
        else:
            stop_candidates = []
            stop_from_offset = self._apply_stop_offset(
                context.avg_cost, offset_loss, quantity
            )
            if stop_from_offset is not None:
                stop_candidates.append(stop_from_offset)
            if stop_loss_price is not None:
                if stop_loss_price >= context.avg_cost - tolerance:
                    stop_candidates.append(stop_loss_price)
                else:
                    logger.warning(
                        "Ignoring inverted stop-loss price for short position | rule=%s symbol=%s avg_cost=%s stop_loss_price=%s",
                        rule.id,
                        context.symbol,
                        context.avg_cost,
                        stop_loss_price,
                    )
            if stop_candidates:
                threshold = min(stop_candidates)
                triggered = price >= threshold - tolerance
                logger.info(
                    "Static stop-loss check | rule=%s symbol=%s side=short price=%s threshold=%s comparator='>=', candidates=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    threshold,
                    stop_candidates,
                    triggered,
                )
                if triggered:
                    difference = max(price - threshold, 0.0)
                    message = (
                        f"Price {price:.2f} reached stop-loss price {threshold:.2f}"
                        if stop_loss_price is not None
                        and math.isclose(threshold, stop_loss_price, rel_tol=1e-9, abs_tol=1e-9)
                        else f"Price {price:.2f} rose {difference:.2f} beyond stop threshold {threshold:.2f}"
                    )
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        message,
                        extra_metrics={**base_metrics, "stop_threshold": threshold},
                    )
                    if event is not None:
                        return event
            profit_candidates = []
            reduction_candidates = []
            profit_from_offset = self._apply_take_profit_offset(
                context.avg_cost, offset_profit, quantity
            )
            if profit_from_offset is not None:
                profit_candidates.append(profit_from_offset)
            if take_profit_price is not None:
                if take_profit_price - tolerance <= context.avg_cost:
                    profit_candidates.append(take_profit_price)
                else:
                    logger.warning(
                        "Ignoring inverted take-profit price for short position | rule=%s symbol=%s avg_cost=%s take_profit_price=%s",
                        rule.id,
                        context.symbol,
                        context.avg_cost,
                        take_profit_price,
                    )
            if dynamic_take_price is not None:
                profit_candidates.append(dynamic_take_price)
            if dynamic_reduce_price is not None:
                reduction_candidates.append(dynamic_reduce_price)
            if profit_candidates:
                threshold = max(profit_candidates)
                triggered = price <= threshold + tolerance
                logger.info(
                    "Static take-profit check | rule=%s symbol=%s side=short price=%s threshold=%s comparator='<=', candidates=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    threshold,
                    profit_candidates,
                    triggered,
                )
                if triggered:
                    difference = max(threshold - price, 0.0)
                    is_dynamic = (
                        dynamic_take_price is not None
                        and math.isclose(
                            threshold,
                            dynamic_take_price,
                            rel_tol=1e-9,
                            abs_tol=1e-9,
                        )
                    )
                    if take_profit_price is not None and math.isclose(
                        threshold, take_profit_price, rel_tol=1e-9, abs_tol=1e-9
                    ):
                        message = (
                            f"Price {price:.2f} reached take-profit price {threshold:.2f}"
                        )
                    elif is_dynamic:
                        message = (
                            f"Price {price:.2f} reached dynamic take-profit level {threshold:.2f}"
                        )
                    else:
                        message = (
                            f"Price {price:.2f} fell {difference:.2f} below take-profit threshold {threshold:.2f}"
                        )
                    metrics = {
                        **base_metrics,
                        "take_profit_threshold": threshold,
                    }
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        message,
                        level=self.settings.warning_event_level,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        return event
            if (
                reduction_candidates
                and not state.forced_reduction_triggered
            ):
                threshold = max(reduction_candidates)
                triggered = price < threshold - tolerance
                logger.info(
                    "Static forced-reduction check | rule=%s symbol=%s side=short price=%s threshold=%s comparator='<=', candidates=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    threshold,
                    reduction_candidates,
                    triggered,
                )
                if triggered:
                    target_position = quantity * FORCED_REDUCTION_TARGET_RATIO
                    message = (
                        f"Price {price:.2f} reached dynamic forced reduction level {threshold:.2f}"
                        if dynamic_reduce_price is not None
                        and math.isclose(
                            threshold,
                            dynamic_reduce_price,
                            rel_tol=1e-9,
                            abs_tol=1e-9,
                        )
                        else f"Price {price:.2f} reached forced reduction threshold {threshold:.2f}"
                    )
                    metrics = {
                        **base_metrics,
                        "forced_reduction_threshold": threshold,
                    }
                    event = self._build_reduce_event(
                        rule,
                        context,
                        now,
                        message=message,
                        reduce_to=target_position,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        state.forced_reduction_triggered = True
                        return event
        return None

    @staticmethod
    def _extract_strategy_exit_config(notes: str | None) -> dict[str, object]:
        if not isinstance(notes, str):
            return {}
        text = notes.strip()
        if not text.startswith("exit_config:"):
            return {}
        raw = text.split(":", 1)[1].strip()
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _coerce_float(value: object | None) -> float | None:
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return number

    @staticmethod
    def _to_text(value: object | None) -> str | None:
        if value is None:
            return None
        token = str(value).strip().lower()
        return token or None

    def _check_trailing_stop(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        state: _RuleState,
        now: datetime,
    ) -> Sequence[RiskEvent]:
        price = context.market_price
        trailing = rule.trailing_stop
        if price is None or trailing is None:
            return ()
        if state.cooldown_until and now < state.cooldown_until:
            return ()

        quantity = context.quantity
        if math.isclose(quantity, 0.0, abs_tol=self._position_epsilon):
            return ()

        percent_ratio = self._coerce_positive(trailing.percent)
        events: list[RiskEvent] = []
        tolerance = 1e-9
        dynamic_take_offset, dynamic_reduce_offset = self._resolve_dynamic_profit_offsets(
            rule, context
        )
        session_progress = self._clamp_session_progress(context.session_progress)
        base_metrics = {
            "daily_atr": context.daily_atr,
            "dynamic_take_profit_offset": dynamic_take_offset,
            "dynamic_forced_reduction_offset": dynamic_reduce_offset,
            "session_progress": session_progress,
        }

        if quantity > 0:
            if state.peak_price is None or price > state.peak_price:
                state.peak_price = price

            peak = state.peak_price or price
            percent_candidate = None
            if percent_ratio is not None:
                profit = max(peak - context.avg_cost, 0.0)
                if profit > 0:
                    percent_candidate = profit * percent_ratio

            loss_threshold = self._resolve_trailing_threshold(
                rule.stop_loss_offset,
                trailing.price_distance,
                percent_candidate,
            )
            if loss_threshold is None:
                return ()
            profit_threshold = self._resolve_trailing_threshold(
                rule.take_profit_offset,
                trailing.price_distance,
                percent_candidate,
                dynamic_take_offset,
            )
            logger.debug(
                "Trailing threshold resolved | rule=%s symbol=%s side=long price=%s loss_threshold=%s profit_threshold=%s percent_candidate=%s",
                rule.id,
                context.symbol,
                price,
                loss_threshold,
                profit_threshold,
                percent_candidate,
            )

            floor_offset = self._coerce_positive(rule.stop_loss_offset) or loss_threshold
            state.stop_floor = context.avg_cost - floor_offset

            candidate_stop = price - loss_threshold
            current_stop = state.trailing_stop_price
            floor = state.stop_floor

            if current_stop is None:
                current_stop = candidate_stop
                state.trailing_stop_has_trailed = False
                state.trailing_stop_last_update_price = price
            elif candidate_stop > current_stop + tolerance:
                current_stop = candidate_stop
                state.trailing_stop_has_trailed = True
                state.trailing_stop_last_update_price = price
            elif candidate_stop < current_stop - tolerance:
                if current_stop <= (floor + tolerance if floor is not None else float("inf")):
                    current_stop = max(candidate_stop, floor if floor is not None else candidate_stop)
            if floor is not None and current_stop is not None:
                if current_stop < floor - tolerance:
                    current_stop = floor
                    state.trailing_stop_last_update_price = price
            state.trailing_stop_price = current_stop

            if profit_threshold is not None:
                candidate_take_profit = price + profit_threshold
                take_profit = state.trailing_take_profit_price
                if take_profit is None or candidate_take_profit > take_profit + tolerance:
                    take_profit = candidate_take_profit
                state.trailing_take_profit_price = take_profit

            if (
                dynamic_reduce_offset is not None
                and not state.forced_reduction_triggered
            ):
                reduction_price = self._apply_directional_offset(
                    context.avg_cost,
                    dynamic_reduce_offset,
                    quantity,
                )
                if reduction_price is not None and price > reduction_price + tolerance:
                    target_position = quantity * FORCED_REDUCTION_TARGET_RATIO
                    metrics = {
                        **base_metrics,
                        "forced_reduction_threshold": reduction_price,
                        "trailing_loss_threshold": loss_threshold,
                        "trailing_profit_threshold": profit_threshold,
                    }
                    event = self._build_reduce_event(
                        rule,
                        context,
                        now,
                        message=(
                            f"Price {price:.2f} reached dynamic forced reduction level {reduction_price:.2f}"
                        ),
                        reduce_to=target_position,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        events.append(event)
                        state.forced_reduction_triggered = True

            stop_price = state.trailing_stop_price
            last_update_price = state.trailing_stop_last_update_price
            stop_distance = (
                abs(price - stop_price) if stop_price is not None else None
            )
            near_threshold = min(
                TRAILING_TRIGGER_TOLERANCE,
                max(loss_threshold * 0.5, tolerance),
            )
            retraced = (
                state.trailing_stop_has_trailed
                and last_update_price is not None
                and price < last_update_price - tolerance
            )
            stop_crossed = (
                stop_price is not None and price <= (stop_price + tolerance)
            )
            stop_near = (
                retraced
                and stop_distance is not None
                and stop_distance <= near_threshold
            )
            triggered = stop_crossed or stop_near
            logger.debug(
                "Trailing stop evaluation | rule=%s symbol=%s side=long price=%s comparator='<=', stop_price=%s candidate_stop=%s floor=%s triggered=%s stop_crossed=%s stop_near=%s",
                rule.id,
                context.symbol,
                price,
                stop_price,
                candidate_stop,
                floor,
                triggered,
                stop_crossed,
                stop_near,
            )

            if triggered:
                metrics = {
                    "trailing_stop_price": stop_price,
                    "trailing_take_profit_price": state.trailing_take_profit_price,
                    "stop_floor": state.stop_floor,
                    "stop_ceiling": state.stop_ceiling,
                    "trailing_loss_threshold": loss_threshold,
                    "trailing_profit_threshold": profit_threshold,
                }
                for key, value in base_metrics.items():
                    if value is not None:
                        metrics[key] = value
                event = self._build_close_event(
                    rule,
                    context,
                    now,
                    f"Price {price:.2f} crossed trailing stop {current_stop:.2f}",
                    extra_metrics=metrics,
                )
                if event is not None:
                    events.append(event)
        else:
            if state.trough_price is None or price < state.trough_price:
                state.trough_price = price

            trough = state.trough_price or price
            percent_candidate = None
            if percent_ratio is not None:
                profit = max(context.avg_cost - trough, 0.0)
                if profit > 0:
                    percent_candidate = profit * percent_ratio

            loss_threshold = self._resolve_trailing_threshold(
                rule.stop_loss_offset,
                trailing.price_distance,
                percent_candidate,
            )
            if loss_threshold is None:
                return ()
            profit_threshold = self._resolve_trailing_threshold(
                rule.take_profit_offset,
                trailing.price_distance,
                percent_candidate,
                dynamic_take_offset,
            )
            logger.debug(
                "Trailing threshold resolved | rule=%s symbol=%s side=short price=%s loss_threshold=%s profit_threshold=%s percent_candidate=%s",
                rule.id,
                context.symbol,
                price,
                loss_threshold,
                profit_threshold,
                percent_candidate,
            )

            ceiling_offset = self._coerce_positive(rule.stop_loss_offset) or loss_threshold
            state.stop_ceiling = context.avg_cost + ceiling_offset

            candidate_stop = price + loss_threshold
            current_stop = state.trailing_stop_price
            ceiling = state.stop_ceiling

            if current_stop is None:
                current_stop = candidate_stop
                state.trailing_stop_has_trailed = False
                state.trailing_stop_last_update_price = price
            elif candidate_stop < current_stop - tolerance:
                current_stop = candidate_stop
                state.trailing_stop_has_trailed = True
                state.trailing_stop_last_update_price = price
            elif candidate_stop > current_stop + tolerance:
                if current_stop >= (ceiling - tolerance if ceiling is not None else float("-inf")):
                    current_stop = min(candidate_stop, ceiling if ceiling is not None else candidate_stop)
            if ceiling is not None and current_stop is not None:
                if current_stop > ceiling + tolerance:
                    current_stop = ceiling
                    state.trailing_stop_last_update_price = price
            state.trailing_stop_price = current_stop

            if profit_threshold is not None:
                candidate_take_profit = price - profit_threshold
                take_profit = state.trailing_take_profit_price
                if take_profit is None or candidate_take_profit < take_profit - tolerance:
                    take_profit = candidate_take_profit
                state.trailing_take_profit_price = take_profit

            if (
                dynamic_reduce_offset is not None
                and not state.forced_reduction_triggered
            ):
                reduction_price = self._apply_directional_offset(
                    context.avg_cost,
                    dynamic_reduce_offset,
                    quantity,
                )
                if reduction_price is not None and price < reduction_price - tolerance:
                    target_position = quantity * FORCED_REDUCTION_TARGET_RATIO
                    metrics = {
                        **base_metrics,
                        "forced_reduction_threshold": reduction_price,
                        "trailing_loss_threshold": loss_threshold,
                        "trailing_profit_threshold": profit_threshold,
                    }
                    event = self._build_reduce_event(
                        rule,
                        context,
                        now,
                        message=(
                            f"Price {price:.2f} reached dynamic forced reduction level {reduction_price:.2f}"
                        ),
                        reduce_to=target_position,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        events.append(event)
                        state.forced_reduction_triggered = True

            stop_price = state.trailing_stop_price
            last_update_price = state.trailing_stop_last_update_price
            stop_distance = (
                abs(price - stop_price) if stop_price is not None else None
            )
            near_threshold = min(
                TRAILING_TRIGGER_TOLERANCE,
                max(loss_threshold * 0.5, tolerance),
            )
            retraced = (
                state.trailing_stop_has_trailed
                and last_update_price is not None
                and price > last_update_price + tolerance
            )
            stop_crossed = (
                stop_price is not None and price >= (stop_price - tolerance)
            )
            stop_near = (
                retraced
                and stop_distance is not None
                and stop_distance <= near_threshold
            )
            triggered = stop_crossed or stop_near
            logger.debug(
                "Trailing stop evaluation | rule=%s symbol=%s side=short price=%s comparator='>=', stop_price=%s candidate_stop=%s ceiling=%s triggered=%s stop_crossed=%s stop_near=%s",
                rule.id,
                context.symbol,
                price,
                stop_price,
                candidate_stop,
                ceiling,
                triggered,
                stop_crossed,
                stop_near,
            )

            if triggered:
                metrics = {
                    "trailing_stop_price": stop_price,
                    "trailing_take_profit_price": state.trailing_take_profit_price,
                    "stop_floor": state.stop_floor,
                    "stop_ceiling": state.stop_ceiling,
                    "trailing_loss_threshold": loss_threshold,
                    "trailing_profit_threshold": profit_threshold,
                }
                for key, value in base_metrics.items():
                    if value is not None:
                        metrics[key] = value
                event = self._build_close_event(
                    rule,
                    context,
                    now,
                    f"Price {price:.2f} crossed trailing stop {current_stop:.2f}",
                    extra_metrics=metrics,
                )
                if event is not None:
                    events.append(event)

        cooldown = (context.execution_policy or self.settings).trailing_cooldown_seconds
        if events and cooldown > 0:
            state.cooldown_until = now + timedelta(seconds=cooldown)
        return tuple(events)

    def _check_atr_trailing_stop(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        state: _RuleState,
        now: datetime,
    ) -> tuple[Sequence[RiskEvent], bool]:
        price = context.market_price
        atr_value = self._resolve_atr_value(context)
        if price is None or atr_value is None or atr_value <= 0:
            return (), False
        multiplier = self._resolve_atr_multiplier(rule)
        if multiplier is None or multiplier <= 0:
            return (), False
        if state.cooldown_until and now < state.cooldown_until:
            return (), True

        cooldown = (context.execution_policy or self.settings).trailing_cooldown_seconds
        quantity = context.quantity
        events: list[RiskEvent] = []
        threshold = atr_value * multiplier
        tolerance = 1e-9
        take_profit_multiplier = self._resolve_atr_take_profit_multiplier(rule)
        take_profit_threshold = (
            atr_value * take_profit_multiplier
            if take_profit_multiplier is not None and take_profit_multiplier > 0
            else None
        )

        if quantity > 0:
            if take_profit_threshold is not None:
                take_profit_price = state.trailing_take_profit_price
                take_profit_triggered = (
                    take_profit_price is not None
                    and price >= take_profit_price - tolerance
                )
                logger.debug(
                    "ATR trailing take-profit check | rule=%s symbol=%s side=long price=%s threshold_price=%s comparator='>=', threshold=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    take_profit_price,
                    take_profit_threshold,
                    take_profit_triggered,
                )
                if take_profit_triggered:
                    metrics = {
                        "atr": atr_value,
                        "atr_multiplier": multiplier,
                        "atr_take_profit_multiplier": take_profit_multiplier,
                        "atr_threshold": threshold,
                        "take_profit_threshold": take_profit_threshold,
                        "take_profit_price": take_profit_price,
                        "market_price": price,
                    }
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        f"Price {price:.2f} reached take-profit price {take_profit_price:.2f}",
                        level=self.settings.warning_event_level,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        events.append(event)
                    if events:
                        if cooldown > 0:
                            state.cooldown_until = now + timedelta(
                                seconds=cooldown
                            )
                        return tuple(events), True
            if state.peak_price is None or price > state.peak_price:
                state.peak_price = price
            peak = state.peak_price or price
            entry_stop_price = context.avg_cost - threshold
            candidate_stop = max(entry_stop_price, peak - threshold)
            stop_price = (
                candidate_stop
                if state.trailing_stop_price is None
                else max(state.trailing_stop_price, candidate_stop)
            )
            state.trailing_stop_price = stop_price
            if take_profit_threshold is not None:
                state.trailing_take_profit_price = price + take_profit_threshold
            triggered = price <= stop_price + tolerance
            logger.debug(
                "ATR trailing stop check | rule=%s symbol=%s side=long price=%s threshold_price=%s entry_stop_price=%s comparator='<=', threshold=%s triggered=%s",
                rule.id,
                context.symbol,
                price,
                stop_price,
                entry_stop_price,
                threshold,
                triggered,
            )
            if triggered:
                metrics = {
                    "atr": atr_value,
                    "atr_multiplier": multiplier,
                    "atr_threshold": threshold,
                    "peak_price": peak,
                    "entry_stop_price": entry_stop_price,
                    "stop_price": stop_price,
                    "market_price": price,
                }
                event = self._build_close_event(
                    rule,
                    context,
                    now,
                    f"Price {price:.2f} breached ATR trailing stop {stop_price:.2f}",
                    extra_metrics=metrics,
                )
                if event is not None:
                    events.append(event)
        else:
            if take_profit_threshold is not None:
                take_profit_price = state.trailing_take_profit_price
                take_profit_triggered = (
                    take_profit_price is not None
                    and price <= take_profit_price + tolerance
                )
                logger.debug(
                    "ATR trailing take-profit check | rule=%s symbol=%s side=short price=%s threshold_price=%s comparator='<=', threshold=%s triggered=%s",
                    rule.id,
                    context.symbol,
                    price,
                    take_profit_price,
                    take_profit_threshold,
                    take_profit_triggered,
                )
                if take_profit_triggered:
                    metrics = {
                        "atr": atr_value,
                        "atr_multiplier": multiplier,
                        "atr_take_profit_multiplier": take_profit_multiplier,
                        "atr_threshold": threshold,
                        "take_profit_threshold": take_profit_threshold,
                        "take_profit_price": take_profit_price,
                        "market_price": price,
                    }
                    event = self._build_close_event(
                        rule,
                        context,
                        now,
                        f"Price {price:.2f} reached take-profit price {take_profit_price:.2f}",
                        level=self.settings.warning_event_level,
                        extra_metrics=metrics,
                    )
                    if event is not None:
                        events.append(event)
                    if events:
                        if cooldown > 0:
                            state.cooldown_until = now + timedelta(
                                seconds=cooldown
                            )
                        return tuple(events), True
            if state.trough_price is None or price < state.trough_price:
                state.trough_price = price
            trough = state.trough_price or price
            entry_stop_price = context.avg_cost + threshold
            candidate_stop = min(entry_stop_price, trough + threshold)
            stop_price = (
                candidate_stop
                if state.trailing_stop_price is None
                else min(state.trailing_stop_price, candidate_stop)
            )
            state.trailing_stop_price = stop_price
            if take_profit_threshold is not None:
                state.trailing_take_profit_price = price - take_profit_threshold
            triggered = price >= stop_price - tolerance
            logger.debug(
                "ATR trailing stop check | rule=%s symbol=%s side=short price=%s threshold_price=%s entry_stop_price=%s comparator='>=', threshold=%s triggered=%s",
                rule.id,
                context.symbol,
                price,
                stop_price,
                entry_stop_price,
                threshold,
                triggered,
            )
            if triggered:
                metrics = {
                    "atr": atr_value,
                    "atr_multiplier": multiplier,
                    "atr_threshold": threshold,
                    "trough_price": trough,
                    "entry_stop_price": entry_stop_price,
                    "stop_price": stop_price,
                    "market_price": price,
                }
                event = self._build_close_event(
                    rule,
                    context,
                    now,
                    f"Price {price:.2f} breached ATR trailing stop {stop_price:.2f}",
                    extra_metrics=metrics,
                )
                if event is not None:
                    events.append(event)

        if events and cooldown > 0:
            state.cooldown_until = now + timedelta(
                seconds=cooldown
            )
        return tuple(events), True

    def _prepare_position_state(
        self, rule_id: str, context: PositionRiskContext, *, now: datetime, update_state: bool = True
    ) -> _RuleState:
        identity = context.execution_identity
        native = context.execution_native_identity
        native_key = (native, rule_id) if native is not None else None
        scoped_key = ((identity, rule_id) if identity is not None else
                      self._account_native_index.get(native_key) if native_key is not None else None)
        legacy_owner = self._legacy_state_owners.get(rule_id)
        legacy_native = self._legacy_native_origins.get(rule_id)
        same_position = (
            (identity is not None and identity == legacy_owner) or
            (native is not None and native == legacy_native and (legacy_owner is None or identity is None))
        )
        state = self._account_state.get(scoped_key) if scoped_key is not None else None
        if not update_state:
            if state is None and (same_position or (identity is None and native is None)):
                state = self._state.get(rule_id)
            state = replace(state) if state is not None else _RuleState()
        elif state is None and scoped_key is not None and context.execution_policy is not None:
            legacy = self._state.get(rule_id)
            # Opting in must not erase a stop watermark or cooldown already
            # established for this exact position. Never copy another position.
            state = replace(legacy) if legacy is not None and same_position else _RuleState()
            self._account_state[scoped_key] = state
            if native_key is not None:
                self._account_native_index[native_key] = scoped_key
            for old_key in tuple(self._account_state):
                # Only the active net-position lifetime participates in this
                # rule. A reopened instrument cannot re-use the closed bucket.
                if old_key != scoped_key and old_key[1] == rule_id and old_key[0][:2] == identity[:2]:
                    self._account_state.pop(old_key, None)
                    for old_native, indexed in tuple(self._account_native_index.items()):
                        if indexed == old_key:
                            self._account_native_index.pop(old_native, None)
        if state is None:
            state = self._state.setdefault(rule_id, _RuleState())
            quantity = context.quantity
            new_sign = 0 if math.isclose(quantity, 0.0, abs_tol=self._position_epsilon) else 1 if quantity > 0 else -1
            if not state.last_position_sign or new_sign != state.last_position_sign or same_position:
                self._legacy_state_owners[rule_id] = identity if identity is not None else legacy_owner if same_position else None
                self._legacy_native_origins[rule_id] = native if native is not None else legacy_native if same_position else None
            else:
                # Continue existing unscoped protection unchanged. If these observations
                # did not prove the same lifecycle, discard provenance, never the stop.
                self._legacy_state_owners.pop(rule_id, None)
                self._legacy_native_origins.pop(rule_id, None)
        quantity = context.quantity
        if math.isclose(quantity, 0.0, abs_tol=self._position_epsilon):
            state.reset()
            return state

        sign = 1 if quantity > 0 else -1
        if sign != state.last_position_sign:
            state.reset()
            state.last_position_sign = sign
            state.last_position_timestamp = now
        else:
            if state.last_position_timestamp is None:
                state.last_position_timestamp = now
            previous_avg_cost = state.last_avg_cost
            if (
                previous_avg_cost is not None
                and not math.isclose(
                    context.avg_cost,
                    previous_avg_cost,
                    abs_tol=max(self._position_epsilon, 1e-9),
                )
            ):
                state.reset()
                state.last_position_sign = sign
                state.last_position_timestamp = now

        if not math.isclose(
            quantity, state.last_position_quantity, abs_tol=self._position_epsilon
        ):
            state.last_position_timestamp = now
        state.last_position_quantity = quantity
        state.last_avg_cost = context.avg_cost
        return state

    def _resolve_atr_take_profit_multiplier(self, rule: RiskRule) -> float | None:
        take_profit_offset = rule.take_profit_offset
        if (rule.rule_type or "").strip().lower() == "strategy_exit":
            config = self._extract_strategy_exit_config(rule.notes)
            if config:
                take_profit_mode = self._to_text(config.get("take_profit_mode"))
                if take_profit_mode == "atr":
                    take_profit_offset = (
                        self._coerce_float(config.get("take_profit_offset"))
                        or take_profit_offset
                    )
                elif take_profit_mode not in {"trail_atr", "trailing_atr", "atr"}:
                    return None
        multiplier = self._coerce_positive(take_profit_offset)
        return multiplier

    def _apply_directional_offset(
        self,
        base_price: float | None,
        offset: float | int | None,
        quantity: float,
    ) -> float | None:
        if base_price is None:
            return None
        numeric_offset = self._coerce_float(offset)
        if numeric_offset is None:
            return None
        sign = self._position_sign(quantity)
        if sign == 0:
            return None
        return base_price + numeric_offset * sign

    def _apply_stop_offset(
        self,
        base_price: float | None,
        offset: float | int | None,
        quantity: float,
    ) -> float | None:
        if base_price is None:
            return None
        distance = self._coerce_positive(offset)
        if distance is None:
            return None
        return base_price - distance if quantity > 0 else base_price + distance

    def _apply_take_profit_offset(
        self,
        base_price: float | None,
        offset: float | int | None,
        quantity: float,
    ) -> float | None:
        if base_price is None:
            return None
        distance = self._coerce_positive(offset)
        if distance is None:
            return None
        return base_price + distance if quantity > 0 else base_price - distance

    def _position_sign(self, quantity: float) -> int:
        if math.isclose(quantity, 0.0, abs_tol=self._position_epsilon):
            return 0
        return 1 if quantity > 0 else -1

    @staticmethod
    def _coerce_float(value: float | int | None) -> float | None:
        if value is None:
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(numeric):
            return None
        return numeric

    @staticmethod
    def _coerce_positive(value: float | int | None) -> float | None:
        numeric = RiskEngine._coerce_float(value)
        if numeric is None:
            return None
        magnitude = abs(numeric)
        if magnitude <= 0:
            return None
        return magnitude

    def _resolve_trailing_threshold(
        self, *candidates: float | int | None
    ) -> float | None:
        values: list[float] = []
        for raw_value in candidates:
            candidate = self._coerce_positive(raw_value)
            if candidate is not None:
                values.append(candidate)
        if not values:
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Resolve trailing threshold | candidates=%s -> None",
                    candidates,
                )
            return None
        resolved = max(values)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Resolve trailing threshold | candidates=%s filtered=%s -> %s",
                candidates,
                values,
                resolved,
            )
        return resolved

    def _resolve_atr_multiplier(self, rule: RiskRule) -> float | None:
        trailing = rule.trailing_stop
        if trailing and trailing.atr_multiplier is not None:
            try:
                value = float(trailing.atr_multiplier)
            except (TypeError, ValueError):
                value = None
            else:
                if math.isfinite(value) and value > 0:
                    logger.debug(
                        "Resolved ATR multiplier from trailing config | rule=%s multiplier=%s",
                        rule.id,
                        value,
                    )
                    return value

        params = rule.atr_params
        candidate: float | None = None
        if isinstance(params, AtrTrailingConfig):
            candidate = params.multiplier
        elif isinstance(params, Mapping):
            for key in ("atr_multiplier", "multiplier", "multiplier_sl", "multiplierSl"):
                raw_value = params.get(key)
                if raw_value is None:
                    continue
                try:
                    candidate = float(raw_value)
                except (TypeError, ValueError):
                    candidate = None
                    continue
                break

        if candidate is None:
            if (rule.rule_type or "").strip().lower() == "strategy_exit":
                config = self._extract_strategy_exit_config(rule.notes)
                if config:
                    raw_value = config.get("stop_loss_offset")
                    if raw_value is not None:
                        try:
                            candidate = float(raw_value)
                        except (TypeError, ValueError):
                            candidate = None
        if candidate is None:
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Resolved ATR multiplier | rule=%s source=%s -> None",
                    rule.id,
                    params,
                )
            return None
        if not math.isfinite(candidate) or candidate <= 0:
            logger.debug(
                "Resolved ATR multiplier rejected | rule=%s value=%s",
                rule.id,
                candidate,
            )
            return None
        logger.debug(
            "Resolved ATR multiplier | rule=%s value=%s",
            rule.id,
            candidate,
        )
        return candidate

    def _resolve_atr_value(self, context: PositionRiskContext) -> float | None:
        atr_value = self._coerce_positive(context.atr_value)
        if atr_value is not None:
            return atr_value
        return self._coerce_positive(context.daily_atr)

    def _clamp_session_progress(self, progress: float | int | None) -> float | None:
        value = self._coerce_float(progress)
        if value is None:
            return None
        return min(max(value, 0.0), 1.0)

    def _resolve_session_factor(
        self, rule: RiskRule, context: PositionRiskContext
    ) -> float:
        decay = self._coerce_positive(rule.session_decay)
        if decay is None:
            return 1.0
        progress = self._clamp_session_progress(context.session_progress)
        if progress is None:
            return 1.0
        scaled = 1.0 - min(decay * progress, 1.0)
        if scaled <= 0:
            return 0.0
        return scaled

    def _resolve_dynamic_profit_offsets(
        self, rule: RiskRule, context: PositionRiskContext
    ) -> tuple[float | None, float | None]:
        atr_ratio = self._coerce_positive(rule.atr_day_percentage)
        daily_atr = self._coerce_positive(context.daily_atr)
        if atr_ratio is None or daily_atr is None:
            return (None, None)
        base_offset = daily_atr * atr_ratio
        if base_offset <= 0:
            return (None, None)
        factor = self._resolve_session_factor(rule, context)
        dynamic_take = base_offset * factor
        if dynamic_take <= 0:
            return (None, None)
        dynamic_reduce = dynamic_take * FORCED_REDUCTION_TARGET_RATIO
        if dynamic_reduce <= 0:
            dynamic_reduce = None
        return (dynamic_take, dynamic_reduce)

    @staticmethod
    def _project_position(context: OrderEvaluationContext) -> float:
        if context.side is OrderSide.BUY:
            return context.current_position + context.quantity
        return context.current_position - context.quantity

    @staticmethod
    def _unrealized_pnl(context: PositionRiskContext) -> float | None:
        if context.unrealized_pnl is not None:
            return context.unrealized_pnl
        price = context.market_price
        if price is None:
            return None
        return (price - context.avg_cost) * context.quantity

    def _build_reduce_event(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        now: datetime,
        *,
        message: str,
        reduce_to: float,
        extra_metrics: Mapping[str, float | int | str | None] | None = None,
    ) -> RiskEvent | None:
        epsilon = self._position_epsilon
        quantity = context.quantity
        if math.isclose(quantity, 0.0, abs_tol=epsilon):
            return None
        desired = reduce_to
        excess = quantity - desired
        side = OrderSide.SELL if quantity > 0 else OrderSide.BUY
        action_quantity = abs(excess) * (context.execution_policy or self.settings).default_reduce_fraction
        if action_quantity < epsilon:
            return None
        action = RiskAction(
            action=RiskActionType.REDUCE_POSITION,
            symbol=context.symbol,
            side=side,
            quantity=action_quantity,
            description="Reduce position to comply with limit",
        )
        metrics = {
            "position": quantity,
            "target_position": desired,
            "excess": excess,
        }
        if extra_metrics:
            for key, value in extra_metrics.items():
                if value is None:
                    continue
                metrics[key] = value
        return RiskEvent(
            rule_id=rule.id,
            symbol=context.symbol,
            message=message,
            level=self.settings.warning_event_level,
            created_at=now,
            metrics=metrics,
            actions=(action,),
        )

    def _build_close_event(
        self,
        rule: RiskRule,
        context: PositionRiskContext,
        now: datetime,
        message: str,
        *,
        level: RiskEventLevel | None = None,
        extra_metrics: Mapping[str, float | int | str | None] | None = None,
    ) -> RiskEvent | None:
        epsilon = self._position_epsilon
        quantity = context.quantity
        abs_quantity = abs(quantity)
        if abs_quantity < epsilon:
            return None
        side = OrderSide.SELL if quantity > 0 else OrderSide.BUY
        action = RiskAction(
            action=RiskActionType.CLOSE_POSITION,
            symbol=context.symbol,
            side=side,
            quantity=abs_quantity,
            description="Exit position due to risk rule",
        )
        metrics = {
            "position": context.quantity,
            "avg_cost": context.avg_cost,
            "market_price": context.market_price,
            "unrealized_pnl": self._unrealized_pnl(context),
        }
        if extra_metrics:
            for key, value in extra_metrics.items():
                if value is None:
                    continue
                metrics[key] = value
        return RiskEvent(
            rule_id=rule.id,
            symbol=context.symbol,
            message=message,
            level=level or self.settings.violation_event_level,
            created_at=now,
            metrics=metrics,
            actions=(action,),
        )
