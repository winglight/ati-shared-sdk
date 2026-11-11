"""Prototype workspace estimates backed by qualified American-model inputs.

A/B are allocation references, not executable individual orders. Selection is
explicit and never changes an already confirmed price or grants an entry.
"""
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING, ROUND_HALF_UP, localcontext
from .canonical import decimal_string, decimal_value as D, utc_datetime
from .economics import signed_net
from .errors import OptionDomainError, require
from .valuation import OptionValuationRequest, value_option


def rounded(value, tick, long):
    require(D(tick) > 0, 'PRICE_TICK_UNKNOWN', "The contract's minimum price increment is required.")
    return decimal_string(max(D(tick), (value / D(tick)).to_integral_value(rounding=ROUND_FLOOR if long else ROUND_CEILING) * D(tick)))


def default_references(legs, entries):
    refs = [dict(leg_id=leg.leg_id, entry=entries[leg.leg_id], stop=D(entries[leg.leg_id])*D('0.73' if leg.ratio>0 else '1.32'),
        take_profit=D(entries[leg.leg_id])*D('1.40' if leg.ratio>0 else '0.67')) for leg in legs]
    entry = sum(leg.ratio*D(ref['entry']) for leg,ref in zip(legs,refs))
    points = {D('0'), *(D(leg.contract.strike) for leg in legs)}
    payoff = [sum(leg.ratio*max(D('0'), spot-D(leg.contract.strike) if leg.contract.right=='C' else D(leg.contract.strike)-spot) for leg in legs) for spot in points]
    tail = sum(leg.ratio for leg in legs if leg.contract.right=='C')
    caps = {'stop': max(D('0'), entry-min(payoff))/2 if tail>=0 else None,
            'take_profit': max(D('0'), max(payoff)-entry)/2 if tail<=0 else None}
    for key,cap in caps.items():
        distance = abs(sum(leg.ratio*(ref[key]-D(ref['entry'])) for leg,ref in zip(legs,refs)))
        for leg,ref in zip(legs,refs):
            if cap is not None and distance>cap and distance>0:
                ref[key] = D(ref['entry'])+(ref[key]-D(ref['entry']))*cap/distance
            raw,entry=ref[key],D(ref['entry'])
            direction=-1 if (key=='stop')==(leg.ratio>0) else 1
            display=max(D('0.01'),raw.quantize(D('0.01'),rounding=ROUND_HALF_UP))
            if direction*(display-entry)<=0 and direction*(raw-entry)>0:
                # SL/TP are allocation references, not individual limit orders.
                # A one-cent entry still has a positive fractional-cent target.
                display=max(D('0.000000000001'),raw.quantize(D('0.000000000001'),rounding=ROUND_HALF_UP))
            require(direction*(display-entry)>0,'PRICE_REFERENCE_UNAVAILABLE',
                'The quote leaves no bounded stop or profit target; adjust the entry reference.')
            ref[key] = decimal_string(display)
    return refs


def workspace_prices(legs, bindings, quotes, scenario, *, groups, buffer, fee_cash, model_inputs=None, allow_partial_quotes=False):
    quotes = {q.contract_id:q for q in quotes}
    ticks = {b.leg_id:b.min_tick for b in bindings}
    bases = {v.contract.contract_id:v for v in model_inputs.valuations} if model_inputs else {}
    count = sum(abs(leg.ratio) for leg in legs)
    require(groups>0 and D(buffer)>=0 and D(fee_cash)>=0, 'PRICE_INPUT_INVALID', 'Groups, buffer and fees must be valid.')
    layers=[]
    for leg in legs:
        q=quotes.get(leg.contract.contract_id); sign=1 if leg.ratio>0 else -1
        quoted=q is not None and q.bid is not None and q.ask is not None and 0<=D(q.bid)<=D(q.ask)
        require(quoted or allow_partial_quotes,
                'QUOTE_MISSING', 'Every fixed leg requires an uncrossed bid/ask snapshot.')
        a=D(q.ask if sign>0 else q.bid)+sign*D(buffer) if quoted else None
        b=None; valuations={}; cached_values={}; scenario_values={}
        def value(spot, at, shift):
            key=(spot,at,shift)
            if key in cached_values:return cached_values[key]
            base=bases.get(leg.contract.contract_id)
            require(base is not None and base.sigma is not None,'MODEL_INPUT_MISSING','Qualified IV, rates, dividends and calendar are required.')
            require(utc_datetime(at) <= utc_datetime(base.last_trade_at), 'VIEW_TARGET_OUTSIDE_CONTRACT', 'Opinion cannot extend past contract expiry.')
            request=OptionValuationRequest.model_validate({**base.model_dump(mode='json'),'underlying_price':spot,
                'target_at':at,'sigma':decimal_string(D(base.sigma)+D(shift)/100),'compute_greeks':False})
            result=value_option(request)
            require(result.convergence=='CONVERGED' and not result.reason_codes,
                result.reason_codes[0] if result.reason_codes else 'MODEL_NOT_CONVERGED','Every model reference must converge.')
            valuations[spot+'@'+at]=result.model_dump(mode='json')
            cached_values[key]=D(result.fair_price)
            return cached_values[key]
        base=bases.get(leg.contract.contract_id)
        if base:
            # B always uses the observed underlying, snapshot IV and remaining time.
            # Research can retain a native IV without an executable option BBO.
            # Do not invent a spread, or present the model as a quoted premium.
            b=value(base.underlying_price,base.valuation_at,scenario.iv_shift_points if scenario.opinion_enabled else '0')+sign*((D(q.ask)-D(q.bid))/2+D(buffer) if quoted else D(buffer))
        if scenario.algorithm!='quote':
            require(base is not None,'MODEL_INPUT_MISSING','The selected pricing method needs server model inputs.')
            if scenario.algorithm=='current': a=value(base.underlying_price,base.valuation_at,'0')+sign*D(buffer)
            elif scenario.algorithm=='trigger':
                at=max((base.valuation_at,scenario.entry_at),key=utc_datetime)
                a=value(scenario.entry_spot,at,scenario.iv_shift_points)+sign*D(buffer)
            else:
                a=value(scenario.target_spot,scenario.target_at,scenario.iv_shift_points)-sign*(D(scenario.target_profit_cash)+D(fee_cash))/(leg.contract.multiplier*groups*count)
        if scenario.opinion_enabled:
            require(base is not None,'MODEL_INPUT_MISSING','User scenarios require qualified server model inputs.')
            entry_at=max((base.valuation_at,scenario.entry_at),key=utc_datetime)
            scenario_values=dict(entry_at=entry_at,target_at=scenario.target_at,
                entry=decimal_string(value(scenario.entry_spot,entry_at,scenario.iv_shift_points)),
                target=decimal_string(value(scenario.target_spot,scenario.target_at,scenario.iv_shift_points)),
                stress=decimal_string(value(scenario.stop_spot,scenario.target_at,scenario.iv_shift_points)))
        layers.append(dict(leg_id=leg.leg_id,a=q.model_dump(mode='json') if q is not None else None,a_price=rounded(a,ticks[leg.leg_id],sign>0) if a is not None else None,
            b=dict(model_price=rounded(b,ticks[leg.leg_id],sign>0) if b is not None else None,research_only=True,
                reason_codes=([] if quoted else ['OPTION_SPREAD_UNAVAILABLE']) if b is not None else ['MODEL_INPUT_NOT_REQUESTED']),model_valuations=valuations,scenario_values=scenario_values))
    defaults=default_references(legs,{layer['leg_id']:layer['a_price'] for layer in layers}) if all(layer['a_price'] is not None for layer in layers) else [None]*len(layers)
    b_defaults=default_references(legs,{layer['leg_id']:layer['b']['model_price'] for layer in layers}) if all(layer['b']['model_price'] is not None for layer in layers) else [None]*len(layers)
    for layer,ref,b_ref in zip(layers,defaults,b_defaults):
        layer['reference']=ref
        layer['b_reference']=b_ref
    return layers
