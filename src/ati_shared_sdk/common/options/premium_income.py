"""Shared full-cash funding and signed-price income management arithmetic."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_FLOOR, localcontext
from zoneinfo import ZoneInfo

from .canonical import decimal_string, decimal_value as D, utc_datetime, utc_string
from .errors import require
from .models import OptionPremiumIncomePolicy


def cash_secured_put_collateral(legs, groups=1):
    """Gross exercise cash, without crediting premium or broker margin relief."""
    require(type(groups) is int and groups > 0, 'QUANTITY_INVALID', 'Positive whole groups are required.')
    if len(legs) != 1 or legs[0].ratio != -1 or legs[0].contract.right != 'P':
        return Decimal(0)
    with localcontext() as ctx:
        ctx.prec = 160
        return D(legs[0].contract.strike) * legs[0].contract.multiplier * groups


def income_exit_terms(policy, *, entry_signed_price, expiry, now, due_at, max_close_debit=None):
    """Draft terms only. Calendar, fees and daily overnight approval stay external.

    The time limit is a conservative calendar-date boundary, not an assumed
    tradable session. Local must close in an eligible session before it.
    """
    policy = OptionPremiumIncomePolicy.model_validate(policy)
    credit = -D(entry_signed_price)
    require(credit > 0, 'INCOME_CREDIT_REQUIRED', 'Income management requires a net credit.')
    cutoff = datetime.combine(date.fromisoformat(expiry) - timedelta(days=policy.exit_dte),
                              time(0), ZoneInfo('America/New_York'))
    deadline = min(cutoff, utc_datetime(due_at))
    require(now < deadline, 'INCOME_EXIT_DEADLINE_PASSED', 'The income holding deadline has passed.')
    with localcontext() as ctx:
        ctx.prec = 160
        stop_debit = credit * (1 + D(policy.stop_loss_credit_multiple))
        if max_close_debit is not None:
            require(D(max_close_debit) > credit, 'INCOME_CREDIT_INVALID', 'Credit must be smaller than the payoff width.')
            stop_debit = min(stop_debit, D(max_close_debit))
        return dict(initial_stop_value=decimal_string(-stop_debit),
                    take_profit_value=decimal_string(-credit * (1 - D(policy.take_profit_fraction))),
                    due_at=utc_string(deadline))


def income_leg_references(legs, references, terms):
    """Allocate net SL/TP references without claiming independently filled legs."""
    refs = {ref['leg_id']: dict(ref) for ref in references}
    require(set(refs) == {leg.leg_id for leg in legs}, 'LEG_PRICE_INVALID', 'Retain every entry reference.')
    short = next(leg for leg in legs if leg.ratio < 0)
    long = next((leg for leg in legs if leg.ratio > 0), None)
    with localcontext() as ctx:
        ctx.prec = 160
        entry = sum(leg.ratio * D(refs[leg.leg_id]['entry']) for leg in legs)
        stop, profit = D(terms['initial_stop_value']), D(terms['take_profit_value'])
        long_stop = long_profit = Decimal(0)
        if long:
            value = D(refs[long.leg_id]['entry'])
            loss_move = min(value/2, (entry-stop)/2).quantize(Decimal('0.000000000001'), rounding=ROUND_FLOOR)
            profit_move = min(value/2, (profit-entry)/2).quantize(Decimal('0.000000000001'), rounding=ROUND_FLOOR)
            require(min(loss_move, profit_move) > 0, 'INCOME_PRICE_ALLOCATION_INVALID', 'Leg precision cannot represent the income exits.')
            long_stop, long_profit = value-loss_move, value+profit_move
            refs[long.leg_id].update(stop=decimal_string(long_stop),take_profit=decimal_string(long_profit))
        refs[short.leg_id].update(stop=decimal_string(long_stop-stop),take_profit=decimal_string(long_profit-profit))
    return [refs[leg.leg_id] for leg in legs]
