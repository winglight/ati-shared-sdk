"""Pure signed-liquidation-value exit policy; no legacy EE imports or dispatch.

Risk persists the result under CAS and obtains an Orders writer fence before
acting. This function never creates a permit or assumes an order was filled.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Literal

from .canonical import decimal_string, decimal_value as D, utc_datetime
from .errors import require
from .models import OptionExitPolicy


@dataclass(frozen=True)
class ExitState:
    effective_stop: Decimal
    highwater: Decimal | None = None
    trailing_active: bool = False


@dataclass(frozen=True)
class ExitDecision:
    action: Literal["HOLD", "CLOSE", "REDUCE_RESIDUAL", "RECONCILE"]
    reason: str | None
    state: ExitState


def tighten_stop(state: ExitState, new_stop_value: str) -> ExitState:
    new_stop = D(new_stop_value)
    require(new_stop >= state.effective_stop, "STOP_LOOSENING_FORBIDDEN", "Effective stop may only increase.")
    return ExitState(new_stop, state.highwater, state.trailing_active)


def evaluate_exit(policy: OptionExitPolicy, state: ExitState, *, now: datetime,
                  liquidation_value: str | None, actual_entry_signed_premium: str | None,
                  residual_exposure: bool = False, emergency_reason: str | None = None,
                  manual_close: bool = False) -> ExitDecision:
    require(now.tzinfo is not None, "TIME_INVALID", "Exit clock must be timezone-aware.")
    decimal_string(state.effective_stop)
    require(state.effective_stop >= D(policy.initial_stop_value), "STOP_LOOSENING_FORBIDDEN", "Persisted stop is below the confirmed stop.")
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
    value = D(liquidation_value)
    with localcontext() as ctx:
        ctx.prec = 160
        stop = state.effective_stop
        highwater = value if state.highwater is None else max(state.highwater, value)
        active = state.trailing_active
        if policy.trailing_enabled:
            require(actual_entry_signed_premium is not None, "ENTRY_PREMIUM_UNKNOWN", "Trailing requires actual matched-group entry premium.")
            active |= value - D(actual_entry_signed_premium) >= D(policy.trailing_activation_profit)
            if active:
                stop = max(stop, highwater - D(policy.trailing_distance))
        decimal_string(stop)
        next_state = ExitState(stop, highwater, active)
        if value <= stop:
            return ExitDecision("CLOSE", "STOP", next_state)
        if policy.take_profit_value is not None and value >= D(policy.take_profit_value):
            return ExitDecision("CLOSE", "TAKE_PROFIT", next_state)
        return ExitDecision("HOLD", None, next_state)
