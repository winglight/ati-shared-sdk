"""Nominal breakeven floor from matched actual fills and final recorded fees."""
from decimal import Decimal, ROUND_CEILING, localcontext

from .canonical import decimal_value as D


def gated_stop(spec,policy,orders,liquidation,premium,*,activation=None):
    terms=policy.profit_gate
    if premium is None or orders is None:return None,'ENTRY_PREMIUM_UNKNOWN'
    fills=orders.opening_fills
    fees={fee.fill_id:fee for fee in orders.opening_fee_revisions}
    if not fills or any(fill.fill_id not in fees or fees[fill.fill_id].status!='FINAL' for fill in fills):
        return None,'PROFIT_GATE_FINAL_FEES_REQUIRED'
    quantities={leg.leg_id:sum(fill.contracts for fill in fills if fill.leg_id==leg.leg_id and not fill.is_bust) for leg in spec.legs}
    groups={quantities[leg.leg_id]//abs(leg.ratio) for leg in spec.legs}
    if len(groups)!=1 or not min(groups) or any(quantities[leg.leg_id]%abs(leg.ratio) for leg in spec.legs):
        return None,'PROFIT_GATE_MATCHED_FILLS_REQUIRED'
    if len({leg.contract.multiplier for leg in spec.legs})!=1:return None,'NET_PRICE_MULTIPLIER_UNSUPPORTED'
    with localcontext() as arithmetic:
        arithmetic.prec=160
        count=groups.pop();multiplier=spec.legs[0].contract.multiplier
        costs=sum((D(fee.fee_cash) for fee in fees.values()),Decimal(0))/count+D(terms.closing_fee_bound_cash_per_group)+D(terms.exit_slippage_bound_cash_per_group)
        net=(D(liquidation)-D(premium))*multiplier-costs
        if net<D(terms.activation_profit_cash_per_group if activation is None else activation):return None,None
        floor=D(premium)+(costs+D(terms.retained_profit_cash_per_group))/multiplier
        return floor.quantize(Decimal('0.000000000001'),rounding=ROUND_CEILING),None
