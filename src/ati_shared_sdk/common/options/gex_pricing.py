"""GEX chain-shape scenario prices using the existing American option model.

OI quantiles supply explicit research scenarios, never price forecasts. Prices
are fixed-leg allocation references; the existing execution guards still own
orders and protection. This provider has no order or account transport.
"""
from datetime import timedelta
from decimal import Decimal

from .canonical import digest, decimal_value as D, decimal_string as S, utc_datetime, utc_string
from .errors import require
from .valuation import OptionValuationRequest, value_option
from .workspace_pricing import rounded

PRICING_RULES=dict(version='gex-chain-scenarios/1.0',scenario_levels=['OI_P10','OI_PEAK','OI_P90','CURRENT_SPOT'],
    research_advice_max_age_seconds=120,
    selection='LOWEST_AND_HIGHEST_SIGNED_COMBINATION_MODEL_VALUE',
    leg_allocation='ENTRY_PREMIUM_WEIGHTED_ADVERSE_OR_FAVORABLE_MOVE_CAPPED_AT_POSITIVE_PREMIUM',forecast=False)
PRICING_HASH=digest(PRICING_RULES)


def allocate_references(legs,entries,target):
    """Allocate a net threshold without changing the existing exit semantics.

    Scenario model prices remain in the evidence. These allocations are *not*
    individual model valuations or limit orders. Every SL/TP leg must retain
    the runtime's adverse/favorable direction, even for offsetting short legs.
    """
    entry=sum(leg.ratio*D(entries[leg.leg_id]) for leg in legs)
    difference=D(target)-entry
    require(difference!=0,'PRICE_REFERENCE_UNAVAILABLE','A distinct net threshold is required.')
    direction=1 if difference>0 else -1
    remaining=abs(difference);active={leg.leg_id:leg for leg in legs};allocated={identity:D('0') for identity in active}
    epsilon=D('0.000000000001')
    while active:
        weights={identity:abs(leg.ratio)*D(entries[identity]) for identity,leg in active.items()}
        total=sum(weights.values());require(total>0,'PRICE_ALLOCATION_INFEASIBLE','Positive entry premiums are required.')
        shares={identity:remaining*weight/total for identity,weight in weights.items()}
        capped=[]
        for identity,leg in active.items():
            increasing=(leg.ratio>0)!=(direction<0)
            if increasing:continue
            cap=(D(entries[identity])-epsilon)*abs(leg.ratio)
            if shares[identity]>=cap:capped.append((identity,max(D('0'),cap)))
        if capped:
            for identity,cap in capped:allocated[identity]=cap;remaining-=cap;active.pop(identity)
            continue
        for identity,share in shares.items():allocated[identity]=share
        remaining=D('0');break
    require(remaining==0,'PRICE_ALLOCATION_INFEASIBLE','The scenario cannot be represented by positive per-leg references.')
    prices=[]
    for leg in legs:
        value=D(entries[leg.leg_id])+direction*allocated[leg.leg_id]/leg.ratio
        value=value.quantize(Decimal('.000000000001'))
        require(value>0 and (value-D(entries[leg.leg_id]))*leg.ratio*direction>0,'PRICE_ALLOCATION_INFEASIBLE','Every reference must preserve a strict adverse/favorable move.')
        prices.append(dict(leg_id=leg.leg_id,price=S(value)))
    return prices


def price_groups(chain_result,legs,bindings,model_inputs,entry_prices,*,horizon_minutes):
    require(chain_result['availability']=='AVAILABLE','CHAIN_INPUT_MISSING','GEX requires a complete frozen chain.')
    features=chain_result['derived_features']
    levels=sorted({features['oi_low_strike'],features['oi_peak_strike'],features['oi_high_strike'],chain_result['normalized_context']['spot']},key=D)
    require(len(levels)>=2,'GEX_LEVELS_INSUFFICIENT','The chain has fewer than two distinct scenario levels.')
    models={base.contract.contract_id:base for base in model_inputs.valuations}
    ticks={binding.leg_id:binding.min_tick for binding in bindings}
    require({leg.contract.contract_id for leg in legs}==set(models),'MODEL_CONTRACT_MISMATCH','Model inputs must match every fixed leg.')
    # All legs use the same explicit target instant; never silently cap expiry.
    valuation_at=max((utc_datetime(base.valuation_at) for base in models.values()))
    target_at=utc_string(valuation_at+timedelta(minutes=horizon_minutes))
    require(all(utc_datetime(target_at)<=utc_datetime(base.last_trade_at) for base in models.values()),
        'VIEW_TARGET_OUTSIDE_CONTRACT','The selected horizon exceeds a fixed contract; choose a shorter horizon.')
    scenarios=[]
    for spot in levels:
        prices=[];valuations=[]
        for leg in legs:
            base=models[leg.contract.contract_id]
            request=OptionValuationRequest.model_validate({**base.model_dump(mode='json'),
                'underlying_price':spot,'target_at':target_at,'compute_greeks':False})
            value=value_option(request)
            require(value.convergence=='CONVERGED' and not value.reason_codes,'MODEL_NOT_CONVERGED','Every GEX scenario must converge.')
            price=rounded(D(value.fair_price),ticks[leg.leg_id],leg.ratio>0)
            prices.append(dict(leg_id=leg.leg_id,price=price))
            valuations.append(value.model_dump(mode='json'))
        by_id={price['leg_id']:price['price'] for price in prices}
        net=S(sum(leg.ratio*D(by_id[leg.leg_id]) for leg in legs))
        scenarios.append(dict(underlying_price=spot,target_at=target_at,leg_prices=prices,signed_net_value=net,model_valuations=valuations))
    entry=S(sum(leg.ratio*D(entry_prices[leg.leg_id]) for leg in legs))
    low=min(scenarios,key=lambda s:(D(s['signed_net_value']),D(s['underlying_price'])))
    high=max(scenarios,key=lambda s:(D(s['signed_net_value']),D(s['underlying_price'])))
    groups=[dict(group_id='entry_prices',label='开仓参考',available=True,reason_codes=[],signed_net_value=entry,
        leg_prices=[dict(leg_id=leg.leg_id,price=entry_prices[leg.leg_id]) for leg in legs],scenario=None)]
    for identity,label,scenario,available in [('sl_prices','SL 情景参考',low,D(low['signed_net_value'])<D(entry)),
            ('tp_prices','TP 情景参考',high,D(high['signed_net_value'])>D(entry))]:
        allocation=allocate_references(legs,entry_prices,scenario['signed_net_value']) if available else []
        by_id={price['leg_id']:D(price['price']) for price in allocation}
        groups.append(dict(group_id=identity,label=label,available=available,reason_codes=[] if available else ['NO_DISTINCT_'+identity.upper()+'_SCENARIO'],
            signed_net_value=S(sum(leg.ratio*by_id[leg.leg_id] for leg in legs)) if available else None,leg_prices=allocation,
            scenario=dict(underlying_price=scenario['underlying_price'],target_at=target_at)))
    groups.append(dict(group_id='structural_exit',label='结构退出',available=False,reason_codes=['CAPABILITY_UNSUPPORTED'],signed_net_value=None,leg_prices=[],scenario=None))
    return dict(pricing_rules=PRICING_RULES,pricing_content_hash=PRICING_HASH,field_groups=groups,scenarios=scenarios,
        target_at=target_at,entry_signed_reference=entry,execution_authority=False,
        limitations=['SL / TP 净值来自明确 OI 情景；逐腿 SL / TP 为保留现有退出方向的净值分配参考，并非各腿在同一情景的模型估值或可执行报价。',
            '固定合约、比例、数量与原有风控保持；只有显式确认保存才可能更新当前交易。'])
