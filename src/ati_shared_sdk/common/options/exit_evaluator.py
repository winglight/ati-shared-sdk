"""Pure signed-liquidation-value exit policy; no legacy EE imports or dispatch.

Risk persists the result under CAS and obtains an Orders writer fence before
acting. This function never creates a permit or assumes an order was filled.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Literal

from .canonical import decimal_string, decimal_value as D, utc_datetime
from .errors import require
from .models import OptionExitPolicy
from .trail_mode import trail_next_levels

if TYPE_CHECKING:
    from .profit_target_trail import ProfitTargetTrail


@dataclass(frozen=True)
class ExitState:
    effective_stop: Decimal
    highwater: Decimal | None = None
    trailing_active: bool = False
    leg_stops: dict[str, Decimal] = field(default_factory=dict)
    underlying_stop: Decimal | None = None
    leg_targets: dict[str, Decimal] = field(default_factory=dict)
    profit_target_trail: ProfitTargetTrail | None = None


@dataclass(frozen=True)
class ExitDecision:
    action: Literal["HOLD", "CLOSE", "REDUCE_RESIDUAL", "RECONCILE"]
    reason: str | None
    state: ExitState
    triggered_legs: tuple[str, ...] = ()


def tighten_stop(state: ExitState, new_stop_value: str) -> ExitState:
    new_stop = D(new_stop_value)
    require(new_stop >= state.effective_stop, "STOP_LOOSENING_FORBIDDEN", "Effective stop may only increase.")
    return ExitState(new_stop, state.highwater, state.trailing_active, state.leg_stops, state.underlying_stop, state.leg_targets)


def evaluate_exit(policy: OptionExitPolicy, state: ExitState, *, now: datetime,
                  liquidation_value: str | None, actual_entry_signed_premium: str | None,
                  residual_exposure: bool = False, emergency_reason: str | None = None,
                  manual_close: bool = False, leg_quotes: dict | None = None,
                  underlying_price: str | None = None, trail_mode=None, allow_profit=True) -> ExitDecision:
    require(now.tzinfo is not None, "TIME_INVALID", "Exit clock must be timezone-aware.")
    decimal_string(state.effective_stop)
    floor = D(policy.initial_stop_value)
    if (state.effective_stop < floor and trail_mode is not None and policy.rule is not None
            and policy.rule.mode in {'any', 'trailLeg'} and state.effective_stop in state.leg_stops.values()):
        # Older per-leg evaluations could persist a leg premium over the signed
        # group floor. Recover a provable violation without loosening any stop.
        state = replace(state, effective_stop=floor)
    require(state.effective_stop >= floor, "STOP_LOOSENING_FORBIDDEN", "Persisted stop is below the confirmed stop.")
    if state.highwater is not None:
        decimal_string(state.highwater)
    action = "REDUCE_RESIDUAL" if residual_exposure else "CLOSE"
    # Priority does not depend on a quote or on the Options process being alive.
    if emergency_reason:
        return ExitDecision(action, emergency_reason, state)
    if now >= utc_datetime(policy.due_at):
        return ExitDecision(action, "DUE_AT", state)
    if manual_close:
        return ExitDecision(action, "MANUAL_CLOSE", state)
    if residual_exposure:
        return ExitDecision("RECONCILE", "RESIDUAL_EXPOSURE", state)
    if liquidation_value is None:
        return ExitDecision("RECONCILE", "MARKET_DATA_UNAVAILABLE", state)
    if trail_mode is not None and trail_mode.net_distance is not None:
        value = D(liquidation_value)
        if value <= state.effective_stop:
            return ExitDecision('CLOSE', 'STOP', state)
        if trail_mode.enabled and allow_profit:
            state = replace(state, effective_stop=max(state.effective_stop, value - D(trail_mode.net_distance)),
                            trailing_active=True)
    if policy.rule is not None:
        return evaluate_rule(policy, state, liquidation_value, leg_quotes, underlying_price,
                             trail_mode=trail_mode, allow_profit=allow_profit)
    value = D(liquidation_value)
    with localcontext() as ctx:
        ctx.prec = 160
        stop = state.effective_stop
        highwater = state.highwater
        active = state.trailing_active
        if allow_profit:
            highwater = value if highwater is None else max(highwater, value)
        if allow_profit and policy.trailing_enabled and (trail_mode is None or trail_mode.net_distance is None):
            require(actual_entry_signed_premium is not None, "ENTRY_PREMIUM_UNKNOWN", "Trailing requires actual matched-group entry premium.")
            active |= value - D(actual_entry_signed_premium) >= D(policy.trailing_activation_profit)
            if active:
                stop = max(stop, highwater - D(policy.trailing_distance))
        decimal_string(stop)
        next_state = ExitState(stop, highwater, active)
        if value <= stop:
            return ExitDecision("CLOSE", "STOP", next_state)
        if allow_profit and policy.take_profit_value is not None and value >= D(policy.take_profit_value):
            return ExitDecision("CLOSE", "TAKE_PROFIT", next_state)
        return ExitDecision("HOLD", None, next_state)


def evaluate_rule(policy, state, value, quotes, underlying_price, *, per_leg_only=False, trail_mode=None,
                  allow_profit=True):
    """V9 fixed distance rules: executable Bid for longs, Ask for shorts.

    The caller supplies only scoped, synchronized and fresh observations. Missing
    an underlying/leg quote suspends that ratchet; it never resets checkpoints.
    The combination's initial risk floor and deadline remain effective.
    """
    rule, value = policy.rule, D(value)
    stop, high = state.effective_stop, state.highwater
    if allow_profit:
        high = value if high is None else max(high, value)
    leg_stops, spot_stop, leg_targets = dict(state.leg_stops), state.underlying_stop, dict(state.leg_targets)
    active = trail_mode.enabled if trail_mode is not None else state.trailing_active
    net_trail = trail_mode is not None and trail_mode.net_distance is not None
    trailing = rule.mode.startswith('trail')
    distance = D(policy.trailing_distance) if trailing else None
    reason = None
    triggered_legs = ()
    if rule.mode == 'trailNet' and not net_trail and allow_profit:
        stop, active = max(stop, high - distance), True
    elif rule.mode in {'any', 'trailLeg'}:
        if quotes is None or set(quotes) != {leg.leg_id for leg in rule.leg_prices}:
            reason = 'LEG_QUOTES_UNAVAILABLE'
        else:
            stop_legs, profit_legs = [], []
            for leg in rule.leg_prices:
                long = D(leg.take_profit) > D(leg.entry)
                price = D(quotes[leg.leg_id]['bid' if long else 'ask'])
                previous = leg_stops.get(leg.leg_id, D(leg.stop))
                if trail_mode is not None and (not trail_mode.enabled or leg.leg_id in trail_mode.distances):
                    target = leg_targets.get(leg.leg_id, D(leg.take_profit))
                    leg_stop, target, stopped, profited = trail_next_levels(
                        trail_mode, leg.leg_id, price=price, stop=previous, target=target, long=long,
                        allow_profit=allow_profit)
                    leg_stops[leg.leg_id], leg_targets[leg.leg_id] = leg_stop, target
                    if stopped:
                        stop_legs.append(leg.leg_id)
                    if profited:
                        profit_legs.append(leg.leg_id)
                    continue
                require(previous >= D(leg.stop) if long else previous <= D(leg.stop),
                        'STOP_LOOSENING_FORBIDDEN', 'A leg checkpoint may only tighten.')
                if rule.mode == 'trailLeg' and allow_profit:
                    previous = max(previous, price-distance) if long else min(previous, price+distance)
                    active = True
                leg_stops[leg.leg_id] = previous
                if (price <= previous if long else price >= previous):
                    stop_legs.append(leg.leg_id)
                activation = D(leg.take_profit)
                reached = allow_profit and (price >= activation if long else price <= activation)
                if rule.trailing_profit_distance is None:
                    if reached and rule.mode == 'any':
                        profit_legs.append(leg.leg_id)
                else:
                    # Activate at the user level. A later pullback through
                    # the ratcheted line requests an exit at the live price.
                    target = leg_targets.get(leg.leg_id)
                    if target is not None and (price <= target if long else price >= target):
                        profit_legs.append(leg.leg_id)
                    if allow_profit and (reached or target is not None):
                        profit_distance = D(rule.trailing_profit_distance)
                        candidate = price - profit_distance if long else price + profit_distance
                        leg_targets[leg.leg_id] = candidate if target is None else (
                            max(target, candidate) if long else min(target, candidate))
            if stop_legs:
                reason, triggered_legs = 'STOP', tuple(stop_legs)
            elif profit_legs:
                reason, triggered_legs = 'TAKE_PROFIT', tuple(profit_legs)
    elif rule.mode == 'trailSpot':
        initial = D(rule.underlying_stop)
        up = rule.underlying_direction == 'UP'
        spot_stop = initial if spot_stop is None else spot_stop
        require(spot_stop >= initial if up else spot_stop <= initial, 'STOP_LOOSENING_FORBIDDEN', 'Underlying checkpoint may only tighten.')
        if underlying_price is None:
            reason = 'UNDERLYING_QUOTE_UNAVAILABLE'
        else:
            spot = D(underlying_price)
            if not net_trail:
                spot_stop = max(spot_stop, spot-distance) if up else min(spot_stop, spot+distance)
                active = True
            if (spot <= spot_stop if up else spot >= spot_stop): reason = 'STOP'
    updated = ExitState(stop, high, active, leg_stops, spot_stop, leg_targets)
    if (trail_mode is None or net_trail) and not per_leg_only and rule.mode in {'net', 'trailNet', 'trailLeg', 'trailSpot'} and value <= stop:
        return ExitDecision('CLOSE', 'STOP', updated)
    if reason in {'STOP', 'TAKE_PROFIT'}:
        return ExitDecision('CLOSE', reason, updated, triggered_legs)
    if allow_profit and (trail_mode is None or net_trail) and not per_leg_only and (rule.mode == 'net' or trailing and rule.keep_take_profit) and policy.take_profit_value is not None and value >= D(policy.take_profit_value):
        return ExitDecision('CLOSE', 'TAKE_PROFIT', updated)
    return ExitDecision('RECONCILE' if reason else 'HOLD', reason, updated)


def amend_exit_policy(old, new, state):
    """An open round can tighten its current object, or add its paired trail."""
    require(new.profit_gate == old.profit_gate, 'EXIT_OBJECT_CHANGED',
            'An active round must retain its frozen profit gate and staged reduction terms.')
    old_mode = old.rule.mode if old.rule else ('trailNet' if old.trailing_enabled else 'net')
    new_mode = new.rule.mode if new.rule else ('trailNet' if new.trailing_enabled else 'net')
    allowed = {'net': {'net', 'trailNet'}, 'any': {'any', 'trailLeg'}}.get(old_mode, {old_mode})
    require(new_mode in allowed, 'EXIT_OBJECT_CHANGED', 'An active round cannot switch its protection object.')
    require(D(new.initial_stop_value) >= state.effective_stop and new.due_at == old.due_at
            and new.overnight == old.overnight and new.max_exit_slippage == old.max_exit_slippage,
            'STOP_LOOSENING_FORBIDDEN', 'Amendment must retain deadlines, slippage and the current stop floor.')
    if old_mode.startswith('trail'):
        require(D(new.trailing_distance) <= D(old.trailing_distance), 'STOP_LOOSENING_FORBIDDEN', 'Trailing distance cannot increase.')
        require(not (old.rule and old.rule.keep_take_profit) or (new.rule and new.rule.keep_take_profit),
                'STOP_LOOSENING_FORBIDDEN', 'An active take-profit cannot be removed.')
    if old.rule and new.rule:
        require(new.rule.underlying_direction == old.rule.underlying_direction,
                'EXIT_OBJECT_CHANGED', 'Underlying direction cannot change during the round.')
        old_legs = {leg.leg_id: leg for leg in old.rule.leg_prices}
        require(set(old_legs) == {leg.leg_id for leg in new.rule.leg_prices}, 'EXIT_OBJECT_CHANGED', 'Fixed legs cannot change.')
        for leg in new.rule.leg_prices:
            previous = old_legs[leg.leg_id]
            long = D(previous.take_profit) > D(previous.entry)
            checkpoint = state.leg_stops.get(leg.leg_id, D(previous.stop))
            require(leg.entry == previous.entry and leg.take_profit == previous.take_profit and (D(leg.stop) >= checkpoint if long else D(leg.stop) <= checkpoint),
                    'STOP_LOOSENING_FORBIDDEN', 'Leg entry is frozen and each stop may only tighten.')
        if old_mode == 'trailSpot':
            checkpoint = state.underlying_stop or D(old.rule.underlying_stop)
            require(D(new.rule.underlying_stop) >= checkpoint if old.rule.underlying_direction == 'UP' else D(new.rule.underlying_stop) <= checkpoint,
                    'STOP_LOOSENING_FORBIDDEN', 'Underlying stop may only tighten.')
    return new


def revise_exit_prices(confirmed, old, new, state, *, user_revision=False, rule_revision=False):
    """Explicit price revision within the original confirmed risk envelope.

    This does not expand account risk, change algorithms, reset a trail, or
    rewrite entry costs. Tighten remains a separate, monotone operation.
    """
    before, after = old.model_dump(mode="json"), new.model_dump(mode="json")
    for key in ("initial_stop_value", "take_profit_value", "rule"):
        before.pop(key, None); after.pop(key, None)
    if rule_revision:
        require(user_revision and old.rule and new.rule and old.rule.mode in {'any','trailLeg'}
                and new.rule.mode in {'any','trailLeg'} and old.profit_gate is None,
                'EXIT_OBJECT_CHANGED', 'Only an explicit user revision may change direct fixed or trailing rules.')
        for key in ('trailing_enabled','trailing_activation_profit','trailing_distance'):
            before.pop(key, None); after.pop(key, None)
    require(before == after, "EXIT_OBJECT_CHANGED", "Price revision cannot change the execution policy.")
    require(user_revision or D(new.initial_stop_value) >= D(confirmed.initial_stop_value),
            "CONFIRMED_RISK_FLOOR", "The stop cannot exceed the original confirmed risk envelope.")
    if old.trailing_enabled and not user_revision:
        require(D(new.initial_stop_value) >= state.effective_stop,
                "TRAIL_CHECKPOINT_PROTECTED", "An active trailing checkpoint cannot be reset.")
    require(rule_revision or (old.take_profit_value is None) == (new.take_profit_value is None),
            "EXIT_OBJECT_CHANGED", "Price revision cannot enable or remove take-profit.")
    require(bool(old.rule) == bool(new.rule), "EXIT_OBJECT_CHANGED", "Protection object cannot change.")
    if old.rule and new.rule:
        old_rule, new_rule = old.rule.model_dump(mode="json"), new.rule.model_dump(mode="json")
        old_legs = {leg.leg_id: leg for leg in old.rule.leg_prices}
        approved = {leg.leg_id: leg for leg in confirmed.rule.leg_prices} if confirmed.rule else {}
        old_rule.pop("leg_prices", None); new_rule.pop("leg_prices", None)
        if rule_revision:
            for key in ('mode','keep_take_profit','trailing_profit_distance'):
                old_rule.pop(key,None);new_rule.pop(key,None)
        require(old_rule == new_rule and set(old_legs) == {leg.leg_id for leg in new.rule.leg_prices},
                "EXIT_OBJECT_CHANGED", "Price revision must retain the rule and fixed legs.")
        for leg in new.rule.leg_prices:
            prior, floor = old_legs[leg.leg_id], approved.get(leg.leg_id)
            require(floor is not None and leg.entry == prior.entry, "EXIT_OBJECT_CHANGED", "Leg entry is frozen.")
            long = D(prior.take_profit) > D(prior.entry)
            require((D(leg.take_profit) > D(leg.entry)) == long,
                    "EXIT_OBJECT_CHANGED", "Take-profit must retain the fixed leg direction.")
            require(user_revision or (D(leg.stop) >= D(floor.stop) if long else D(leg.stop) <= D(floor.stop)),
                    "CONFIRMED_RISK_FLOOR", "Leg stop cannot exceed its original confirmed risk envelope.")
            if old.rule.mode == "trailLeg" and not user_revision:
                checkpoint = state.leg_stops.get(leg.leg_id, D(prior.stop))
                require(D(leg.stop) >= checkpoint if long else D(leg.stop) <= checkpoint,
                        "TRAIL_CHECKPOINT_PROTECTED", "A trailing leg checkpoint cannot be reset.")
    return new
