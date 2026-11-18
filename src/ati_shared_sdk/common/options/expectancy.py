"""Account-neutral option cash flows and declared scenario statistics."""
from decimal import Decimal, ROUND_HALF_EVEN, localcontext

from .canonical import decimal_string, decimal_value as D
from .economics import expiry_risk, order_cashflow
from .errors import require

VERSION = '1.0.0'
ZERO = Decimal(0)
TAIL = Decimal('0.05')


def cash_string(value):
    with localcontext() as context:
        context.prec = 80
        return decimal_string(value.quantize(Decimal('.01'), rounding=ROUND_HALF_EVEN))


def intrinsic(legs, spot):
    return sum((leg.ratio * max(ZERO, spot - D(leg.contract.strike) if leg.contract.right == 'C'
                                else D(leg.contract.strike) - spot) for leg in legs), ZERO)


def fixed_cashflows(legs, entry, groups, *, open_fee=None, settlement_fee=None, impact=ZERO):
    """Gross price includes the quoted side; impact is incremental per share."""
    multiplier = legs[0].contract.multiplier
    entry_cash = order_cashflow(entry, groups, multiplier)
    fees_known = open_fee is not None and settlement_fee is not None
    cost = impact * groups * multiplier
    gross_risk = expiry_risk(legs, entry_signed_price=entry, groups=groups)
    net_risk = expiry_risk(legs, entry_signed_price=entry, groups=groups,
        total_fee_bound_cash=decimal_string(open_fee + settlement_fee + cost)) if fees_known else None
    return dict(entry_cashflow_gross=cash_string(entry_cash),
        gross_max_expiry_loss_cash=cash_string(gross_risk.max_loss_cash) if gross_risk.max_loss_cash is not None else None,
        net_max_expiry_loss_cash=cash_string(net_risk.max_loss_cash) if net_risk and net_risk.max_loss_cash is not None else None,
        unbounded=gross_risk.unbounded, incremental_impact_cash=cash_string(cost))


def summarize(outcomes):
    """Aggregate complete (weight, net cash) outcomes. Zero belongs in the denominator."""
    require(bool(outcomes) and all(w > 0 for w, _ in outcomes) and sum(w for w, _ in outcomes) == 1,
        'SCENARIO_WEIGHTS_INVALID', 'Scenario weights must be positive and sum to one.')
    mean = sum(w * value for w, value in outcomes)
    wins = sum(w for w, value in outcomes if value > 0)
    losses = sum(w for w, value in outcomes if value < 0)
    remaining, tail = TAIL, ZERO
    ordered = sorted(outcomes, key=lambda item: item[1])
    for weight, value in ordered:
        take = min(remaining, weight)
        tail += take * value
        remaining -= take
        if remaining == 0:
            break
    shift = Decimal('.1')
    return dict(net_ev_cash=cash_string(mean), prob_profit_net=decimal_string(wins),
        prob_flat_net=decimal_string(1 - wins - losses),
        expected_win_cash=cash_string(sum(w * v for w, v in outcomes if v > 0) / wins) if wins else None,
        expected_loss_cash=cash_string(-sum(w * v for w, v in outcomes if v < 0) / losses) if losses else None,
        cvar95_loss_cash=cash_string(max(ZERO, -tail / TAIL)),
        ev_sensitivity_cash=[cash_string((1 - shift) * mean + shift * value)
            for value in (ordered[0][1], ordered[-1][1])])
