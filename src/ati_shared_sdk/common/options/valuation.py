"""Versioned escrowed-dividend American CRR research valuation.

Pure numerical research: no provider, storage, account capability or order grant.
Decimal wire amounts are retained in the input hash; the tree uses binary64.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from functools import lru_cache
import math
from typing import Literal
from zoneinfo import ZoneInfo

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .canonical import canonical_bytes, decimal_value as D, decimal_string, digest, strict_json_loads, utc_datetime, utc_string
from .errors import OptionDomainError, require
from .models import CanonicalContract

MODEL_VERSION='american_escrowed_crr.v1'
YEAR_SECONDS=365*86400
STEPS=(512,1024,2048,4096)


class ValuationModel(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True,frozen=True)


class ZeroRatePoint(ValuationModel):
    tenor_seconds:int=Field(gt=0)
    zero_rate:str

    @model_validator(mode='after')
    def valid(self):
        D(self.zero_rate)
        return self


class ValuationDividend(ValuationModel):
    ex_at:str
    announced_at:str
    amount:str
    currency:Literal['USD']='USD'

    @model_validator(mode='after')
    def valid(self):
        require(utc_datetime(self.announced_at)<=utc_datetime(self.ex_at) and D(self.amount)>=0,
            'DIVIDEND_INPUT_INVALID','Cash dividend requires a nonnegative amount and known announcement time')
        return self


class ValuationTolerance(ValuationModel):
    net_tick:str
    risk_budget_cash:str
    contract_quantity:int=Field(ge=1)

    @model_validator(mode='after')
    def valid(self):
        require(D(self.net_tick)>0 and D(self.risk_budget_cash)>0,'MODEL_TOLERANCE_INVALID','Positive tick and risk budget required')
        return self


class OptionValuationRequest(ValuationModel):
    contract:CanonicalContract
    underlying_price:str
    valuation_at:str
    target_at:str
    last_trade_at:str
    sigma:str|None
    iv_source:str|None
    iv_as_of:str|None
    rate_curve:list[ZeroRatePoint]
    curve_as_of:str
    curve_version:str=Field(min_length=1)
    dividends:list[ValuationDividend]
    dividend_coverage_complete:bool
    dividend_coverage_from:str
    dividend_coverage_to:str
    dividend_version:str=Field(min_length=1)
    calendar_version:str=Field(min_length=1)
    tolerance:ValuationTolerance
    model_id:Literal['american_escrowed_crr.v1']=MODEL_VERSION
    compute_greeks:bool=True

    @model_validator(mode='after')
    def valid(self):
        origin,target,expiry=(utc_datetime(value) for value in (self.valuation_at,self.target_at,self.last_trade_at))
        require(D(self.underlying_price)>0 and D(self.contract.strike)>0,'MODEL_PRICE_INVALID','Spot and strike must be positive')
        require(self.contract.exercise_style=='AMERICAN' and self.contract.currency=='USD' and self.contract.multiplier>0,
            'MODEL_CONTRACT_UNSUPPORTED','Use an American USD contract with a positive multiplier')
        require(target>=origin,'MODEL_TIME_INVALID','Scenario target cannot precede the known valuation input')
        require(expiry.astimezone(ZoneInfo('America/New_York')).date().isoformat()==self.contract.expiry,
            'MODEL_CALENDAR_MISMATCH','Last trade time must use the contract expiry calendar')
        require(utc_datetime(self.curve_as_of)<=origin,'MODEL_INPUT_NOT_POINT_IN_TIME','Rate curve was not known at valuation')
        require(utc_datetime(self.dividend_coverage_from)<=utc_datetime(self.dividend_coverage_to),
            'DIVIDEND_COVERAGE_UNKNOWN','Dividend coverage is reversed')
        if self.sigma is not None:
            require(Decimal('0.0001')<=D(self.sigma)<=5,'MODEL_SIGMA_INVALID','Volatility must be in [0.0001,5]')
        if self.iv_as_of is not None:
            require(utc_datetime(self.iv_as_of)<=origin,'MODEL_INPUT_NOT_POINT_IN_TIME','IV was not known at valuation')
        require(all(utc_datetime(item.announced_at)<=origin for item in self.dividends),
            'MODEL_INPUT_NOT_POINT_IN_TIME','Dividend was not announced at valuation')
        tenors=[point.tenor_seconds for point in self.rate_curve]
        require(tenors==sorted(set(tenors)),'RATE_CURVE_INVALID','Rate tenors must be strictly increasing')
        return self


class OptionValuationResult(ValuationModel):
    fair_price:str|None
    delta:str|None=None
    gamma:str|None=None
    theta_per_calendar_day:str|None=None
    vega_per_vol_point:str|None=None
    used_steps:int
    estimated_error:str|None
    estimated_cash_error:str|None
    convergence:Literal['CONVERGED','NOT_CONVERGED','UNAVAILABLE','EXPIRED']
    input_hash:str
    model_version:Literal['american_escrowed_crr.v1']=MODEL_VERSION
    assumption_flags:list[str]
    reason_codes:list[str]
    dividend_grid_errors_seconds:list[str]
    research_only:Literal[True]=True
    execution_authority:Literal[False]=False


def _wire(value):
    return decimal_string(Decimal(str(value)).quantize(Decimal('0.000000000001'),rounding=ROUND_HALF_EVEN))


def _seconds(start,end):
    return (end-start).total_seconds()


def _rate(request,seconds):
    require(bool(request.rate_curve) and seconds<=request.rate_curve[-1].tenor_seconds,
        'RATE_COVERAGE_UNKNOWN','Rate curve does not cover remaining maturity')
    return float(np.interp(seconds,[p.tenor_seconds for p in request.rate_curve],[float(D(p.zero_rate)) for p in request.rate_curve]))


def _intrinsic(spot,strike,right):
    return max(0.,spot-strike if right=='C' else strike-spot)


def _tree(request,spot,sigma,start,n):
    """Escrowed recombining tree with remaining cash dividends at each node."""
    end=utc_datetime(request.last_trade_at)
    seconds=_seconds(start,end)
    strike=float(D(request.contract.strike))
    if seconds<=0:return _intrinsic(spot,strike,request.contract.right),[],False
    r=_rate(request,seconds)
    dt=seconds/YEAR_SECONDS/n
    log_up=sigma*math.sqrt(dt)
    up=math.exp(log_up);down=1/up
    growth=math.exp(r*dt)
    probability=(growth-down)/(up-down)
    require(math.isfinite(probability) and 0<=probability<=1,'INVALID_TREE_PROBABILITY','CRR probability is outside [0,1]')
    discount=math.exp(-r*dt)
    dividends=[];errors=[]
    for item in request.dividends:
        when=utc_datetime(item.ex_at)
        if not start<when<end:continue
        offset=_seconds(start,when)
        grid=int(round(offset/(seconds/n)))
        error=abs(grid*(seconds/n)-offset)
        errors.append(error)
        dividends.append((offset,grid,float(D(item.amount))))
    prepaid=spot-sum(amount*math.exp(-r*offset/YEAR_SECONDS) for offset,_,amount in dividends)
    require(prepaid>0,'DIVIDEND_PREPAID_SPOT_INVALID','Escrowed spot is nonpositive')
    # A fixed global node grid avoids exponentiating every node during rollback.
    exponents=np.arange(-n,n+1,dtype=np.float64)*log_up
    require(np.max(exponents)<700,'MODEL_NUMERICAL_RANGE','Tree stock range exceeds binary64')
    prices=prepaid*np.exp(exponents)
    terminal=prices[::2]
    value=np.maximum(terminal-strike,0.) if request.contract.right=='C' else np.maximum(strike-terminal,0.)
    root_early=False
    for level in range(n-1,-1,-1):
        node_seconds=level*(seconds/n)
        remaining=sum(amount*math.exp(-r*(offset-node_seconds)/YEAR_SECONDS) for offset,grid,amount in dividends if grid>level or level==0)
        stock=prices[n-level:n+level+1:2]+remaining
        exercise=np.maximum(stock-strike,0.) if request.contract.right=='C' else np.maximum(strike-stock,0.)
        continuation=discount*((1-probability)*value[:-1]+probability*value[1:])
        if level==0:root_early=bool(exercise[0]>0 and exercise[0]>=continuation[0]-1e-10)
        value=np.maximum(exercise,continuation)
    result=float(value[0])
    require(math.isfinite(result),'MODEL_NUMERICAL_RANGE','Tree value is not finite')
    return result,errors,root_early


def _solve(request,spot,sigma,start):
    multiplier=request.contract.multiplier*request.tolerance.contract_quantity
    cash_limit=min(1.,float(D(request.tolerance.risk_budget_cash))*.005)
    price_limit=min(float(D(request.tolerance.net_tick))/4,.005,cash_limit/multiplier)
    previous=None;error=None;last=None;errors=[];early=False;code=None
    for n in STEPS:
        try:last,errors,early=_tree(request,spot,sigma,start,n)
        except OptionDomainError as exc:
            if exc.code=='INVALID_TREE_PROBABILITY':code=exc.code;continue
            raise
        code=None
        if previous is not None:
            error=abs(last-previous)
            if error<=price_limit and all(value<=60 for value in errors):
                return dict(price=last,steps=n,error=error,converged=True,grid_errors=errors,early=early,code=None)
        previous=last
    return dict(price=last,steps=STEPS[-1],error=error,converged=False,grid_errors=errors,early=early,
        code=code or ('DIVIDEND_TIME_DISCRETIZATION' if any(value>60 for value in errors) else 'MODEL_NOT_CONVERGED'))


def value_option(request:OptionValuationRequest)->OptionValuationResult:
    """Return explicit approximate research evidence; never certify entry."""
    request=OptionValuationRequest.model_validate(request.model_dump(mode='json') if isinstance(request,OptionValuationRequest) else request)
    # Evidence is independently checked at each service boundary. Reuse only
    # pure numerical work for exactly identical normalized inputs, including all
    # source versions, times, tolerances and requested sensitivities. Current
    # source freshness, approvals and entry authority are checked by callers.
    # Immutable bytes avoid sharing a mutable result across validators/callers.
    return OptionValuationResult.model_validate(strict_json_loads(_cached_value(canonical_bytes(request.model_dump(mode='json')))))


@lru_cache(maxsize=512)
def _cached_value(request_wire:bytes)->bytes:
    request=OptionValuationRequest.model_validate(strict_json_loads(request_wire))
    return canonical_bytes(_value_option(request).model_dump(mode='json'))


def _value_option(request:OptionValuationRequest)->OptionValuationResult:
    fingerprint=digest(request.model_dump(mode='json'))
    start,end=utc_datetime(request.target_at),utc_datetime(request.last_trade_at)
    spot=float(D(request.underlying_price))
    common=dict(input_hash=fingerprint,assumption_flags=['RESEARCH_ONLY','ESCROWED_CASH_DIVIDEND_APPROXIMATION',
        'BINARY64_NUMERICAL_MODEL','ACT_365_UTC_SECONDS','CONTINUOUS_ZERO_CURVE_LINEAR_TENOR_INTERPOLATION'])
    def unavailable(code):
        return OptionValuationResult(**common,fair_price=None,used_steps=0,estimated_error=None,estimated_cash_error=None,
            convergence='UNAVAILABLE',reason_codes=[code],dividend_grid_errors_seconds=[])
    if start>=end:
        return OptionValuationResult(**common,fair_price=_wire(_intrinsic(spot,float(D(request.contract.strike)),request.contract.right)),
            used_steps=0,estimated_error='0',estimated_cash_error='0',convergence='EXPIRED',reason_codes=['EXPIRED'],dividend_grid_errors_seconds=[])
    if not request.dividend_coverage_complete or utc_datetime(request.dividend_coverage_from)>utc_datetime(request.valuation_at) or utc_datetime(request.dividend_coverage_to)<end:
        return unavailable('DIVIDEND_COVERAGE_UNKNOWN')
    if request.sigma is None or not request.iv_source or request.iv_as_of is None:return unavailable('IV_INPUT_MISSING')
    sigma=float(D(request.sigma))
    try:solution=_solve(request,spot,sigma,start)
    except OptionDomainError as exc:
        if exc.code in {'RATE_COVERAGE_UNKNOWN','DIVIDEND_PREPAID_SPOT_INVALID','MODEL_NUMERICAL_RANGE'}:return unavailable(exc.code)
        raise
    reasons=[solution['code']] if solution['code'] else []
    if solution['early']:
        common['assumption_flags'].append('DISCONTINUOUS_SENSITIVITY')
    if solution['price'] is None:return unavailable(solution['code'])
    greeks={}
    if request.compute_greeks and solution['converged']:
        bump=max(.01,.001*spot)
        day_step=min(86400.,_seconds(start,end)/10)
        inputs=dict(spot_up=(spot+bump,sigma,start),spot_down=(spot-bump,sigma,start),
            vol_up=(spot,sigma+.0001,start),vol_down=(spot,sigma-.0001,start),
            later=(spot,sigma,start+timedelta(seconds=day_step)))
        children={}
        for key,(child_spot,child_sigma,child_start) in inputs.items():
            if child_spot<=0 or not .0001<=child_sigma<=5:continue
            try:children[key]=_solve(request,child_spot,child_sigma,child_start)
            except OptionDomainError:continue
        def qualified(*keys):return all(key in children and children[key]['converged'] for key in keys)
        if qualified('spot_up','spot_down'):
            greeks['delta']=_wire((children['spot_up']['price']-children['spot_down']['price'])/(2*bump))
            greeks['gamma']=_wire((children['spot_up']['price']-2*solution['price']+children['spot_down']['price'])/bump**2)
        if qualified('vol_up','vol_down'):
            greeks['vega_per_vol_point']=_wire((children['vol_up']['price']-children['vol_down']['price'])/.0002*.01)
        if qualified('later'):
            greeks['theta_per_calendar_day']=_wire((children['later']['price']-solution['price'])/(day_step/86400))
        if len(greeks)!=4:reasons.append('GREEKS_NOT_CONVERGED')
        near_dividend=any(abs(_seconds(start,utc_datetime(item.ex_at)))<=86400 for item in request.dividends)
        if near_dividend or any(child['early']!=solution['early'] for child in children.values()):
            common['assumption_flags'].append('DISCONTINUOUS_SENSITIVITY')
    elif request.compute_greeks:reasons.append('GREEKS_NOT_CONVERGED')
    reported_error=_wire(solution['error']) if solution['error'] is not None else None
    # Cash reporting must be the exact unit conversion of the published error.
    # A second binary64 multiplication can round differently on macOS/Linux
    # even when the published per-unit error and all model prices agree.
    with localcontext() as arithmetic:
        arithmetic.prec=160
        cash_error=decimal_string(D(reported_error)*request.contract.multiplier*request.tolerance.contract_quantity) if reported_error is not None else None
    return OptionValuationResult(**common,**greeks,fair_price=_wire(solution['price']),used_steps=solution['steps'],
        estimated_error=reported_error,
        estimated_cash_error=cash_error,
        convergence='CONVERGED' if solution['converged'] else 'NOT_CONVERGED',reason_codes=reasons,
        dividend_grid_errors_seconds=[_wire(value) for value in solution['grid_errors']])


class ImpliedVolatilityResult(ValuationModel):
    sigma:str|None
    iterations:int
    price_error:str|None
    input_hash:str
    reason_codes:list[str]
    model_version:Literal['american_escrowed_crr.v1']=MODEL_VERSION
    assumption_flags:list[str]=Field(default_factory=lambda:['RESEARCH_ONLY','INVERTED_IV_IS_NOT_ALPHA'])


def implied_volatility(request:OptionValuationRequest,market_price:str,*,quote_at:str,quote_source:str,max_age_ms:int=30000)->ImpliedVolatilityResult:
    """Bracketed interpolation; only qualified subvaluations support an IV.

    Interpolate within the price bracket to avoid repeatedly solving expensive
    American trees far from the root. Bisection every fourth iteration and an
    interior clamp preserve bounded progress even for nearly flat deep ITM/OTM
    curves. The model, convergence checks and price tolerance are unchanged.
    """
    price=D(market_price)
    require(price>=0,'MODEL_PRICE_INVALID','Option quote cannot be negative')
    request=OptionValuationRequest.model_validate(request.model_dump(mode='json'))
    origin=utc_datetime(request.valuation_at)
    quoted=utc_datetime(quote_at)
    require(type(max_age_ms) is int and max_age_ms>=0,'QUOTE_INPUT_INVALID','Quote age bound must be a nonnegative integer')
    fingerprint=digest(dict(request=request.model_dump(mode='json'),market_price=market_price,quote_at=quote_at,quote_source=quote_source,max_age_ms=max_age_ms))
    common=dict(input_hash=fingerprint)
    if not quote_source or quoted>origin or origin-quoted>timedelta(milliseconds=max_age_ms):
        return ImpliedVolatilityResult(**common,sigma=None,iterations=0,price_error=None,reason_codes=['QUOTE_STALE_OR_UNQUALIFIED'])
    if origin>=utc_datetime(request.last_trade_at):
        return ImpliedVolatilityResult(**common,sigma=None,iterations=0,price_error=None,reason_codes=['EXPIRED'])
    def solve(vol):
        candidate=OptionValuationRequest.model_validate(dict(request.model_dump(mode='json'),sigma=_wire(vol),
            iv_source='BOUNDED_QUOTE_INVERSION:'+quote_source,iv_as_of=request.valuation_at,target_at=request.valuation_at,compute_greeks=False))
        return value_option(candidate)
    low,high=.0001,5.
    # Model bounds are stricter than a generic [intrinsic, stock/strike] check.
    lower,upper=solve(low),solve(high)
    if upper.fair_price is None or lower.fair_price is None and 'INVALID_TREE_PROBABILITY' not in lower.reason_codes:
        return ImpliedVolatilityResult(**common,sigma=None,iterations=0,price_error=None,reason_codes=['IV_MODEL_INPUT_UNAVAILABLE'])
    lower_bound=D(lower.fair_price) if lower.fair_price is not None else Decimal(str(_intrinsic(
        float(D(request.underlying_price)),float(D(request.contract.strike)),request.contract.right)))
    if not lower_bound<=price<=D(upper.fair_price):
        return ImpliedVolatilityResult(**common,sigma=None,iterations=0,price_error=None,reason_codes=['QUOTE_OUTSIDE_MODEL_BOUNDS'])
    error=None
    low_price, high_price = float(lower_bound), float(D(upper.fair_price))
    for iteration in range(1,101):
        fraction = (float(price)-low_price)/(high_price-low_price) if high_price>low_price else .5
        if iteration % 4 == 0 or not math.isfinite(fraction): fraction=.5
        mid=low+(high-low)*min(.95,max(.05,fraction))
        result=solve(mid)
        if result.fair_price is None:
            return ImpliedVolatilityResult(**common,sigma=None,iterations=iteration,price_error=None,reason_codes=['IV_MODEL_NOT_CONVERGED'])
        error=D(result.fair_price)-price
        if abs(error)<=Decimal('.001') or high-low<=.000001:
            return ImpliedVolatilityResult(**common,sigma=_wire(mid) if result.convergence=='CONVERGED' else None,iterations=iteration,
                price_error=decimal_string(abs(error)),reason_codes=[] if result.convergence=='CONVERGED' else ['IV_MODEL_NOT_CONVERGED'])
        if result.convergence!='CONVERGED' and (result.estimated_error is None or abs(error)<=D(result.estimated_error)):
            return ImpliedVolatilityResult(**common,sigma=None,iterations=iteration,price_error=decimal_string(abs(error)),reason_codes=['IV_MODEL_NOT_CONVERGED'])
        if error>0:high,high_price=mid,float(D(result.fair_price))
        else:low,low_price=mid,float(D(result.fair_price))
    return ImpliedVolatilityResult(**common,sigma=None,iterations=100,price_error=decimal_string(abs(error)) if error is not None else None,
        reason_codes=['IV_NOT_CONVERGED'])
