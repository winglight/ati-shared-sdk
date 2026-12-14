"""Opt-in trailing against signed group liquidation after the fixed TP."""

from dataclasses import replace
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import Field, model_serializer

from .account_evidence import EvidenceModel
from .canonical import decimal_string as S, decimal_value as D, utc_datetime
from .errors import OptionDomainError
from .exit_evaluator import ExitDecision
from .models import OptionExitPolicy


class ProfitTargetTrail(EvidenceModel):
    enabled: bool
    distance: str | None = None
    peak: str | None = None
    stop: str | None = None
    quote_times: dict[str, str] = Field(default_factory=dict)
    profile: Literal['PROFIT_LOCK'] | None = None

    @model_serializer(mode='wrap')
    def preserve_original_profile(self, handler):
        result = handler(self)
        if self.profile is None:
            result.pop('profile', None)
        return result

    def accepts(self, quotes):
        return all(q.contract_id not in self.quote_times
                   or utc_datetime(q.as_of) >= utc_datetime(self.quote_times[q.contract_id]) for q in quotes)


def supports_profit_target_trail(policy):
    if isinstance(policy, OptionExitPolicy):
        policy = policy.model_dump(mode='json')
    rule = policy.get('rule') or {}
    if policy.get('trailing_enabled') or policy.get('profit_gate') is not None:
        return False
    if rule.get('mode') == 'any':
        return bool(rule.get('leg_prices')) and rule.get('trailing_profit_distance') is None
    return rule.get('mode') in {None, 'net'} and policy.get('take_profit_value') is not None


def after_target_stop(peak, premium, risk, effective_stop, *, profit_lock=False):
    if profit_lock:
        return max(effective_stop, premium + Decimal('.5') * risk,
                   peak - max(Decimal('.75') * risk, Decimal('.35') * (peak - premium)))
    return max(effective_stop, peak - Decimal('1.75') * risk)


def follow_profit_target(mode, decision, *, value, premium, initial_stop, can_activate, quotes, allow_peak=True):
    """Keep native stops and priority exits, only replacing the fixed TP trigger."""
    if value is None or decision.action not in {'HOLD', 'CLOSE'} or (
            decision.action == 'CLOSE' and decision.reason not in {'TAKE_PROFIT', 'STOP'}):
        return decision, None
    price = D(value)
    state = decision.state
    if mode.stop is not None and price <= max(state.effective_stop, D(mode.stop)):
        return ExitDecision('CLOSE', 'STOP', state), None
    if decision.reason == 'STOP' or not mode.enabled or not allow_peak:
        return decision, None

    with localcontext() as context:
        context.prec = 160
        distance = mode.distance
        if distance is None:
            if decision.reason != 'TAKE_PROFIT' or not can_activate or price <= state.effective_stop:
                return decision, None
            # Fall back to the original TP if actual fills cannot establish positive R.
            if premium is None or D(premium) <= D(initial_stop):
                return decision, 'PROFIT_TARGET_TRAIL_R_UNAVAILABLE'
            try:
                distance = S((D(premium) - D(initial_stop)) * Decimal('1.75'))
            except OptionDomainError:
                return decision, 'PROFIT_TARGET_TRAIL_R_UNAVAILABLE'

        peak = price if mode.peak is None else max(price, D(mode.peak))
        stop = (after_target_stop(peak, D(premium), D(premium) - D(initial_stop), state.effective_stop, profit_lock=True)
                if mode.profile == 'PROFIT_LOCK' and premium is not None and D(premium) > D(initial_stop)
                else max(state.effective_stop, peak - D(distance)))
        tracking = mode.model_copy(update=dict(distance=distance, peak=S(peak), stop=S(stop),
            quote_times={**mode.quote_times, **{q.contract_id: q.as_of for q in quotes}}))
    return ExitDecision('HOLD', None, replace(state, effective_stop=stop, highwater=peak,
        trailing_active=True, profit_target_trail=tracking)), None
