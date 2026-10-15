"""The numerical surface and bounds declared in V9.2 section 12.2."""
from copy import deepcopy
from datetime import UTC,datetime,timedelta
from decimal import Decimal
from itertools import product
import math

import numpy as np
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import digest,utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.valuation import OptionValuationRequest,value_option,implied_volatility


def request_for(right='C',days=30,strike='100',rate='0.03',dividend=False,greeks=False):
    start=datetime(2026,10,5,14,tzinfo=UTC)
    end=start+timedelta(days=days) if days else start+timedelta(hours=2)
    contract=dict(contract_id='opt_'+'0'*64,underlying='SPY',expiry=end.date().isoformat(),right=right,strike=strike,
        currency='USD',multiplier=100,exercise_style='AMERICAN',settlement='PHYSICAL',deliverable_id='STANDARD_100_SHARES')
    contract['contract_id']='opt_'+content_hash('CanonicalContract',contract)
    ex=start+(end-start)/2+timedelta(seconds=15)
    return OptionValuationRequest(contract=contract,underlying_price='100',valuation_at=utc_string(start),target_at=utc_string(start),
        last_trade_at=utc_string(end),sigma='0.2',iv_source='SYNTHETIC_DECLARED_IV',iv_as_of=utc_string(start),
        rate_curve=[dict(tenor_seconds=31536000,zero_rate=rate)],curve_as_of=utc_string(start),curve_version='synthetic-rate-1',
        dividends=[dict(ex_at=utc_string(ex),announced_at=utc_string(start-timedelta(days=1)),amount='1',currency='USD')] if dividend else [],
        dividend_coverage_complete=True,dividend_coverage_from=utc_string(start),dividend_coverage_to=utc_string(end),
        dividend_version='synthetic-dividends-1',calendar_version='synthetic-calendar-1',
        tolerance=dict(net_tick='0.01',risk_budget_cash='1000',contract_quantity=1),compute_greeks=greeks)


def changed(request,**values):
    return OptionValuationRequest.model_validate(dict(request.model_dump(mode='json'),**values))


def european_reference(request):
    start=datetime.fromisoformat(request.target_at.replace('Z','+00:00'))
    end=datetime.fromisoformat(request.last_trade_at.replace('Z','+00:00'))
    t=(end-start).total_seconds()/(365*86400)
    spot,strike,sigma,rate=100.,float(request.contract.strike),float(request.sigma),float(request.rate_curve[0].zero_rate)
    d1=(math.log(spot/strike)+(rate+.5*sigma*sigma)*t)/(sigma*math.sqrt(t));d2=d1-sigma*math.sqrt(t)
    normal=lambda x:.5*(1+math.erf(x/math.sqrt(2)))
    if request.contract.right=='C':return spot*normal(d1)-strike*math.exp(-rate*t)*normal(d2)
    return strike*math.exp(-rate*t)*normal(-d2)-spot*normal(-d1)


def reference_tree(request,n=8192):
    """Independent stock-grid rollback at double the production maximum.

    Uses exact event inclusion rather than the production dividend grid mapping.
    No implementation internals or production values are imported.
    """
    start=datetime.fromisoformat(request.target_at.replace('Z','+00:00'))
    end=datetime.fromisoformat(request.last_trade_at.replace('Z','+00:00'))
    seconds=(end-start).total_seconds();t=seconds/(365*86400)
    r=float(request.rate_curve[0].zero_rate);sigma=float(request.sigma);k=float(request.contract.strike)
    divs=[((datetime.fromisoformat(d.ex_at.replace('Z','+00:00'))-start).total_seconds(),float(d.amount)) for d in request.dividends]
    prepaid=100.-sum(amount*math.exp(-r*offset/(365*86400)) for offset,amount in divs)
    step=sigma*math.sqrt(t/n);u=math.exp(step);d=1/u
    probability=(math.exp(r*t/n)-d)/(u-d);discount=math.exp(-r*t/n)
    stock=prepaid*np.exp(np.arange(n+1)*2*step-n*step)
    payoff=lambda s:np.maximum(s-k,0.) if request.contract.right=='C' else np.maximum(k-s,0.)
    values=payoff(stock)
    for level in range(n-1,-1,-1):
        stock=stock[:-1]/d
        now=level*seconds/n
        cash=sum(amount*math.exp(-r*(offset-now)/(365*86400)) for offset,amount in divs if offset>now)
        values=np.maximum(discount*((1-probability)*values[:-1]+probability*values[1:]),payoff(stock+cash))
    return float(values[0])


@pytest.mark.parametrize('right,days,strike,rate,dividend',list(product(('C','P'),(0,1,5,30),('80','100','120'),('-0.01','0','0.03'),(False,True))))
def test_declared_american_numerical_surface(right,days,strike,rate,dividend):
    request=request_for(right,days,strike,rate,dividend)
    result=value_option(request)
    original=result.model_dump(mode='json')
    # Repeated evidence checks cannot share mutable cached result objects.
    repeated=value_option(request)
    repeated.reason_codes.append('caller-edit')
    assert value_option(request).model_dump(mode='json')==original
    revised=value_option(changed(request,calendar_version='synthetic-calendar-2'))
    assert revised.input_hash!=result.input_hash and revised.fair_price==result.fair_price
    assert result.fair_price is not None
    price=float(result.fair_price);k=float(strike)
    intrinsic=max(0.,100-k if right=='C' else k-100)
    t=((days*86400 if days else 7200)/(365*86400))
    assert intrinsic-1e-9<=price<=(100 if right=='C' else k*max(1,math.exp(-float(rate)*t)))+1e-8
    assert result.input_hash==digest(request.model_dump(mode='json'))
    if result.estimated_error is not None:
        assert Decimal(result.estimated_cash_error)==Decimal(result.estimated_error)*request.contract.multiplier*request.tolerance.contract_quantity
    assert result.research_only and not result.execution_authority
    if result.convergence=='CONVERGED':
        assert float(result.estimated_error)<=.0025+1e-12
        assert all(float(error)<=60 for error in result.dividend_grid_errors_seconds)
        # American calls with zero dividends/nonnegative rates have the
        # independent European price as their numerical benchmark.
        expected=european_reference(request) if right=='C' and not dividend and float(rate)>=0 else reference_tree(request)
        assert abs(price-expected)<=.0025+1e-7,(result,expected)
    else:
        assert set(result.reason_codes)&{'MODEL_NOT_CONVERGED','DIVIDEND_TIME_DISCRETIZATION'}


def test_greeks_units_expiry_inputs_and_bounded_iv():
    request=request_for(greeks=True)
    result=value_option(request)
    assert result.convergence=='CONVERGED'
    assert 0<float(result.delta)<1 and float(result.gamma)>=0
    assert float(result.vega_per_vol_point)>0 and float(result.theta_per_calendar_day)<0
    quote=dict(quote_at=request.valuation_at,quote_source='SYNTHETIC_DECLARED_QUOTE')
    inverted=implied_volatility(request,result.fair_price,**quote)
    assert inverted.sigma is not None and abs(float(inverted.sigma)-.2)<.0002,inverted
    assert inverted.iterations<=100 and 'INVERTED_IV_IS_NOT_ALPHA' in inverted.assumption_flags
    assert implied_volatility(request,'101',**quote).reason_codes==['QUOTE_OUTSIDE_MODEL_BOUNDS']
    assert implied_volatility(changed(request,target_at=request.last_trade_at),result.fair_price,**quote).sigma==inverted.sigma
    expired=value_option(changed(request,target_at=request.last_trade_at))
    assert expired.convergence=='EXPIRED' and expired.fair_price=='0' and expired.delta is None
    assert value_option(changed(request,dividend_coverage_complete=False)).reason_codes==['DIVIDEND_COVERAGE_UNKNOWN']
    assert value_option(changed(request,sigma=None)).reason_codes==['IV_INPUT_MISSING']
    assert value_option(changed(request,rate_curve=[])).reason_codes==['RATE_COVERAGE_UNKNOWN']
    with pytest.raises(ValidationError,match='MODEL_PRICE_INVALID'):changed(request,underlying_price='0')
    with pytest.raises(ValidationError,match='MODEL_SIGMA_INVALID'):changed(request,sigma='5.1')
    # Original time pin, source metadata and quantity all participate in identity.
    quantity=value_option(changed(request,tolerance=dict(net_tick='0.01',risk_budget_cash='1',contract_quantity=100)))
    assert quantity.input_hash!=result.input_hash and not quantity.execution_authority
    if quantity.convergence=='CONVERGED':assert Decimal(quantity.estimated_cash_error)<=Decimal('.005')


def test_dividend_grid_and_known_input_boundaries():
    request=request_for('P',30,'100','0',True)
    dividend=deepcopy(request.model_dump(mode='json')['dividends'][0])
    dividend['ex_at']='2026-10-05T14:03:00Z'
    result=value_option(changed(request,dividends=[dividend]))
    assert 'DIVIDEND_TIME_DISCRETIZATION' in result.reason_codes and result.convergence=='NOT_CONVERGED'
    future=deepcopy(dividend);future['announced_at']='2026-10-05T14:01:00Z'
    with pytest.raises(ValidationError,match='MODEL_INPUT_NOT_POINT_IN_TIME'):changed(request,dividends=[future])
    small=value_option(changed(request,underlying_price='0.5'))
    assert small.reason_codes==['DIVIDEND_PREPAID_SPOT_INVALID']
    boundary=value_option(changed(request,sigma='0.0001',compute_greeks=True))
    assert boundary.delta is None or boundary.vega_per_vol_point is None


@pytest.mark.parametrize('right,days,strike', product(('C', 'P'), (1, 30), ('95', '100', '105')))
def test_bracketed_iv_reprices_with_unchanged_american_tolerance(right, days, strike):
    request = changed(request_for(right, days, strike), sigma='0.35')
    price = value_option(request).fair_price
    quote = dict(quote_at=request.valuation_at, quote_source='SYNTHETIC_IV_REGRESSION')
    result = implied_volatility(request, price, **quote)
    assert result.sigma is not None, result
    repriced = value_option(changed(request, sigma=result.sigma))
    assert repriced.convergence == 'CONVERGED'
    assert abs(Decimal(repriced.fair_price)-Decimal(price)) <= Decimal('.001')
    assert result.iterations <= 100
    # Inversion cannot turn an old or missing quote into qualified model input.
    quoted = datetime.fromisoformat(request.valuation_at.replace('Z', '+00:00'))-timedelta(seconds=31)
    assert implied_volatility(request, price, quote_at=utc_string(quoted),
        quote_source=quote['quote_source']).reason_codes == ['QUOTE_STALE_OR_UNQUALIFIED']
