"""Declared finite model stress grid; sampled minima are never global bounds."""
from decimal import Decimal, ROUND_FLOOR, localcontext
from itertools import product

from pydantic import Field, model_validator

from .canonical import decimal_value as D, decimal_string, utc_datetime
from .economics import conservative_limit
from .errors import require
from .valuation import OptionValuationRequest, ValuationModel, value_option


class StressScenarioCap(ValuationModel):
    spot_min: str
    spot_max: str
    spot_step: str
    target_times: list[str] = Field(min_length=1,max_length=3)
    iv_shifts: list[str] = Field(min_length=2,max_length=5)
    maximum_loss_cash: str
    round_trip_fee_bound_cash: str
    liquidity_haircut_cash: str
    cash_basis: str = 'TOTAL_GROUPS'

    @model_validator(mode='after')
    def domain(self):
        require(0<D(self.spot_min)<D(self.spot_max) and D(self.spot_step)>0,
            'STRESS_DOMAIN_INVALID','Declare a positive bounded spot domain and step.')
        count=(D(self.spot_max)-D(self.spot_min))/D(self.spot_step)
        require(count==count.to_integral_value() and count<=20,'STRESS_DOMAIN_INVALID','The spot step must exactly partition at most 20 intervals.')
        require(len(set(self.target_times))==len(self.target_times) and len(set(self.iv_shifts))==len(self.iv_shifts),
            'STRESS_DOMAIN_INVALID','Stress times and IV shifts must be unique.')
        require(min(D(v) for v in self.iv_shifts)<=0<=max(D(v) for v in self.iv_shifts),
            'STRESS_DOMAIN_INVALID','Stress IV shifts must bracket the unchanged surface.')
        require(self.cash_basis=='TOTAL_GROUPS' and all(D(v)>=0 for v in
            (self.maximum_loss_cash,self.round_trip_fee_bound_cash,self.liquidity_haircut_cash)),
            'STRESS_DOMAIN_INVALID','Loss, fee and liquidity budgets are nonnegative total-group USD.')
        for stamp in self.target_times:utc_datetime(stamp)
        return self


def stress_cap_limit(legs,base,terms,*,valuation_at,target_at,groups,net_tick,maximum_signed_debit):
    require(len({leg.contract.multiplier for leg in legs})==1,'NET_PRICE_MULTIPLIER_UNSUPPORTED','Stress cap requires equal multipliers.')
    now,end=utc_datetime(valuation_at),utc_datetime(target_at)
    require(all(now<utc_datetime(t)<=end and all(utc_datetime(t)<=utc_datetime(v.last_trade_at) for v in base.values())
        for t in terms.target_times),'STRESS_TIME_INVALID','Every stress time must follow valuation and precede the fixed target and all last-trade times.')
    lo,hi,step=D(terms.spot_min),D(terms.spot_max),D(terms.spot_step)
    spots={lo+step*i for i in range(int((hi-lo)/step)+1)}
    # Interior payoff kinks are explicitly included even when off the step grid.
    spots.update(D(leg.contract.strike) for leg in legs if lo<=D(leg.contract.strike)<=hi)
    require(len(spots)*len(terms.target_times)*len(terms.iv_shifts)<=128,
        'STRESS_GRID_TOO_LARGE','Declare at most 128 complete spot/time/IV combinations.')
    scenarios=[]
    with localcontext() as arithmetic:
        arithmetic.prec=160
        for spot,stamp,shift in product(sorted(spots),sorted(terms.target_times,key=utc_datetime),sorted(terms.iv_shifts,key=D)):
            cash=Decimal(0);rows=[]
            for leg in legs:
                original=base[leg.contract.contract_id]
                require(original.sigma is not None and D(original.sigma)+D(shift)>0,
                    'STRESS_IV_INVALID','Every stressed leg IV must remain positive.')
                request=OptionValuationRequest.model_validate(dict(original.model_dump(mode='json'),
                    underlying_price=decimal_string(spot),target_at=stamp,sigma=decimal_string(D(original.sigma)+D(shift))))
                value=value_option(request)
                require((value.convergence=='CONVERGED' and not value.reason_codes) or
                    (value.convergence=='EXPIRED' and utc_datetime(stamp)==utc_datetime(original.last_trade_at)),
                    'MODEL_NOT_CONVERGED','Every stress-grid leg must meet the declared model tolerance.')
                cash+=groups*leg.ratio*leg.contract.multiplier*D(value.fair_price)
                rows.append(dict(leg_id=leg.leg_id,**value.model_dump(mode='json')))
            liquidation=cash-D(terms.liquidity_haircut_cash)
            scenarios.append(dict(underlying_price=decimal_string(spot),target_at=stamp,iv_shift_decimal=shift,
                liquidation_cash=decimal_string(liquidation),legs=rows))
        minimum=min(D(v['liquidation_cash']) for v in scenarios)
        cap=(minimum+D(terms.maximum_loss_cash)-D(terms.round_trip_fee_bound_cash))/(groups*legs[0].contract.multiplier)
        limit=conservative_limit(decimal_string(min(cap,D(maximum_signed_debit))),net_tick)
        points={Decimal(0),*(D(leg.contract.strike) for leg in legs)}
        payoff=[sum((leg.ratio*max(Decimal(0),spot-D(leg.contract.strike) if leg.contract.right=='C'
            else D(leg.contract.strike)-spot) for leg in legs),Decimal(0)) for spot in points]
        lower,upper=min(payoff),max(payoff)
        tail=sum(leg.ratio for leg in legs if leg.contract.right=='C')
        require((limit>0 if lower>=0 else limit<0 if upper<=0 and tail==0 else True)
            and (tail<0 or limit>=lower) and (tail>0 or limit<upper),
            'STRESS_PRICE_INFEASIBLE','Stress loss budget produces no economically valid signed entry price.')
        sampled_loss=groups*legs[0].contract.multiplier*limit+D(terms.round_trip_fee_bound_cash)-minimum
        calculation=dict(entry_signed_limit=decimal_string(limit),maximum_entry_signed_debit=decimal_string(cap.quantize(Decimal('0.000000000001'),rounding=ROUND_FLOOR)),
            minimum_sampled_liquidation_cash=decimal_string(minimum),sampled_loss_cash=decimal_string(sampled_loss),
            scenario_count=len(scenarios),interior_strikes_included=True,global_worst_case_proven=False,
            cash_basis='TOTAL_GROUPS',groups=groups)
    return calculation,scenarios
