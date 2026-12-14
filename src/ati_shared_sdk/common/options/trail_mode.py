"""Fixed-distance Copilot protection for an already opened option order."""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from .account_evidence import EvidenceModel, Identifier
from .canonical import decimal_string as S, decimal_value as D, utc_datetime
from .economics import liquidation_has_depth
from .errors import require
from .models import ExecutionTarget

TrailKind = Literal['IMMEDIATE', 'AFTER_PROFIT_TARGET']


class ProtectionTrailToggle(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_revision: int = Field(ge=0)
    enabled: bool
    kind: TrailKind = 'IMMEDIATE'

    @model_serializer(mode='wrap')
    def preserve_original_toggle(self, handler):
        wire = handler(self)
        if self.kind == 'IMMEDIATE':
            wire.pop('kind', None)
        return wire


class TrailDistances(EvidenceModel):
    stop: str
    target: str
    tick: str

    @model_validator(mode='after')
    def positive(self):
        require(min(D(self.stop), D(self.target), D(self.tick)) > 0,
                'TRAIL_LEVELS_UNAVAILABLE', 'Trail distances and native tick must be positive.')
        return self


class OptionTrailMode(EvidenceModel):
    enabled: bool
    distances: dict[str, TrailDistances]
    quote_times: dict[str, str]
    net_distance: str | None = None

    @model_validator(mode='after')
    def net_scope(self):
        require(self.net_distance is None or (not self.distances and D(self.net_distance) > 0),
                'TRAIL_LEVELS_UNAVAILABLE', 'Net trail distance must be positive.')
        return self

    @model_serializer(mode='wrap')
    def preserve_per_leg_wire(self, handler):
        result = handler(self)
        if self.net_distance is None:
            result.pop('net_distance', None)
        return result

    def accepts(self, quotes):
        return all(quote.contract_id not in self.quote_times
                   or utc_datetime(quote.as_of) >= utc_datetime(self.quote_times[quote.contract_id])
                   for quote in quotes)

    def observed(self, quotes):
        return self.model_copy(update={'quote_times': {
            **self.quote_times, **{quote.contract_id: quote.as_of for quote in quotes}}})


def trail_next_levels(mode, leg_id, *, price, stop, target, long, allow_profit=True):
    """Check the armed levels first, then move the lines for the next quote."""
    hit_stop = price <= stop if long else price >= stop
    hit_target = allow_profit and (price >= target if long else price <= target)
    if hit_stop or hit_target or not mode.enabled or not allow_profit:
        return stop, target, hit_stop, hit_target

    distances = mode.distances[leg_id]
    tick = D(distances.tick)
    stop_candidate = (price - D(distances.stop) if long else price + D(distances.stop))
    stop_candidate = (stop_candidate / tick).to_integral_value(
        rounding=ROUND_FLOOR if long else ROUND_CEILING) * tick
    target_candidate = (price + D(distances.target) if long else price - D(distances.target))
    target_candidate = (target_candidate / tick).to_integral_value(
        rounding=ROUND_CEILING if long else ROUND_FLOOR) * tick
    return (max(stop, stop_candidate) if long else min(stop, stop_candidate),
            target_candidate if target_candidate > 0 else target, False, False)


def anchor_trail(price, stop, target, *, long, tick):
    direction = Decimal(1) if long else Decimal(-1)
    stop_distance, target_distance = direction * (price - stop), direction * (target - price)
    require(stop_distance > 0 and target_distance > 0,
            'TRAIL_LEVEL_CROSSED', 'The quote has reached an effective SL or TP. Keep the current protection.')
    return TrailDistances(stop=S(stop_distance), target=S(target_distance), tick=tick)


def change_trail_mode(details, *, enabled, quotes, net_value=None):
    """Use the effective per-leg levels, including persisted trailing checkpoints."""
    policy = details.exit_policy_override or details.spec.exit_policy
    previous = details.trail_mode
    if (previous is None and not enabled) or (previous is not None and previous.enabled == enabled):
        return {}
    held = {leg.leg_id: leg.signed_contracts for leg in details.session.actual_legs if leg.signed_contracts}
    if enabled:
        require(liquidation_has_depth(details.spec.legs, quotes, held), 'TRAIL_QUOTE_UNAVAILABLE',
                'The displayed liquidation side must cover each held leg to anchor a trail.')
    if policy.rule is None or policy.rule.mode not in {'any', 'trailLeg'}:
        distance = None
        if enabled:
            stop = D(details.session.effective_stop_value)
            require(net_value is not None and D(net_value) > stop, 'TRAIL_LEVEL_CROSSED',
                    'The combination has reached its effective stop.')
            distance = S(D(net_value) - stop)
        mode = OptionTrailMode(enabled=enabled, distances={}, quote_times=previous.quote_times if previous else {},
                               net_distance=distance if enabled else previous.net_distance)
        return dict(trail_mode=mode.observed(quotes) if enabled else mode,
                    trail_revision=details.trail_revision + 1, trailing_active=enabled)
    bindings = {binding.leg_id: binding.min_tick for binding in details.spec.bindings}
    prices = {quote.contract_id: quote for quote in quotes}
    contracts = {leg.leg_id: leg.contract.contract_id for leg in details.spec.legs}
    stops, targets, distances = {}, {}, {}
    for leg in policy.rule.leg_prices:
        key = leg.leg_id
        if key not in held:
            continue
        long = held[key] > 0
        stop = D(details.leg_stops.get(key, leg.stop))
        target = D(details.leg_targets.get(key, leg.take_profit)) if previous else D(leg.take_profit)
        if enabled:
            quote = prices.get(contracts[key])
            require(quote is not None, 'TRAIL_QUOTE_UNAVAILABLE', 'Every remaining leg needs a current executable quote.')
            price = D(quote.bid if long else quote.ask)
            legacy_pullback = (details.leg_targets.get(key) if previous is None
                               and policy.rule.trailing_profit_distance is not None else None)
            if legacy_pullback is not None:
                # A legacy T07 pullback is a protective floor/ceiling. Carry
                # it into SL before seeding the Copilot forward profit target.
                stop = max(stop, D(legacy_pullback)) if long else min(stop, D(legacy_pullback))
                offset = D(policy.rule.trailing_profit_distance)
                tick = D(bindings[key])
                target = (price + offset if long else price - offset) / tick
                target = target.to_integral_value(rounding=ROUND_CEILING if long else ROUND_FLOOR) * tick
            require(min(price, stop, target) > 0, 'TRAIL_LEVELS_UNAVAILABLE', 'Effective option protection levels must be positive.')
            distances[key] = anchor_trail(price, stop, target, long=long, tick=bindings[key])
        stops[key], targets[key] = S(stop), S(target)
    require(stops.keys() == held.keys() and bool(stops), 'TRAIL_HOLDING_UNAVAILABLE', 'Each remaining leg needs effective protection.')
    mode = OptionTrailMode(enabled=enabled, distances=distances,
                           quote_times=previous.quote_times if previous else {})
    return dict(trail_mode=mode.observed(quotes) if enabled else mode,
                trail_revision=details.trail_revision + 1, leg_stops=stops, leg_targets=targets,
                trailing_active=enabled)
