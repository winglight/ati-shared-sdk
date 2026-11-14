"""Synthetic source proofs; no broker calls, config writes or execution authority."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (BrokerOptionBinding, OptionExecutionRequest, OptionLegIntent,
    NativeOptionCostObservation, OrderPreview, option_request_hash)
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarSource, OptionTradingSession

from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence, _financial_metrics
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.ibkr_fees import IBKROptionFeeConfig, IBKROptionFeeProfileSource, estimate, config_hash
from ati_shared_sdk.common.options.market import OptionMarketEvidence, OptionMarketQuery
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarEvidence, OptionMarketCalendarQuery, calendar_deadlines
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.profile_fee_evidence import NativeOpenProfileFeeEvidence
from test_paper_entry_model import long_spec

NOW = utc_datetime('2026-11-16T15:00:00Z')


def sources(golden, family='LONG_CALL', margin='100'):
    base = long_spec(golden, 'LONG_CALL' if family == 'LONG_CALL' else 'LONG_STRADDLE')
    raw = base.model_dump(mode='json')
    def shift(value):
        if isinstance(value, dict): return {k: shift(v) for k, v in value.items()}
        if isinstance(value, list): return [shift(v) for v in value]
        if isinstance(value, str): return value.replace('2026-10-28','2026-11-16').replace('2026-10-30','2026-11-18')
        return value
    raw = shift(raw)
    for i, (leg, binding) in enumerate(zip(raw['legs'], raw['bindings'])):
        if family in {'CALL_DEBIT_VERTICAL', 'CALL_CREDIT_VERTICAL'}:
            leg['contract'].update(right='C', strike=str(720 + i * 2))
            leg['ratio'] = (1 if i == 0 else -1) * (1 if family == 'CALL_DEBIT_VERTICAL' else -1)
        leg['contract']['contract_id'] = 'opt_' + content_hash('CanonicalContract', leg['contract'])
        binding.update(contract_id=leg['contract']['contract_id'], exchange='BOX', metadata_hash=digest(leg['contract']), qualified_at=utc_string(NOW-timedelta(seconds=10)))
    if family == 'CALL_CREDIT_VERTICAL':
        raw['order_policy']['entry_signed_limit'] = '-0.91'
        raw['exit_policy'].update(initial_stop_value='-1.4', take_profit_value='-0.3')
    spec = OptionExecutionSpec.model_validate(raw)
    scope = market_scope(spec.execution_target)
    cq = OptionMarketCalendarQuery(context=spec.execution_target, legs=spec.legs, bindings=spec.bindings, trade_date='2026-11-16')
    native_calendar = OptionCalendar(scope=scope, trade_date=cq.trade_date, timezone='America/New_York',
        observed_at=utc_string(NOW-timedelta(seconds=1)), expires_at=utc_string(NOW+timedelta(minutes=5)), revision='synthetic',
        sources=(OptionCalendarSource('https://example.invalid/synthetic',utc_string(NOW-timedelta(seconds=1)),
            '2026-11-16T00:00:00Z','2026-11-17T00:00:00Z','synthetic'),),
        sessions=tuple(OptionTradingSession(l.contract.contract_id,cq.trade_date,True,'2026-11-16T14:30:00Z','2026-11-16T21:00:00Z',
            '2026-11-16T21:00:00Z','2026-11-16T21:00:00Z',None,()) for l in spec.legs))
    due, entry, reasons = calendar_deadlines(cq,native_calendar,'IMPLEMENTED')
    cw = dict(query=cq.model_dump(mode='json'),calendar=dataclass_to_payload(native_calendar),due_at=due,entry_deadline=entry,
        capability_status='IMPLEMENTED',expires_at=native_calendar.expires_at,reason_codes=reasons)
    calendar = OptionMarketCalendarEvidence(evidence_hash=digest(cw),**cw)
    mq = OptionMarketQuery(context=spec.execution_target,legs=spec.legs,bindings=spec.bindings,purpose='ENTRY',max_age_ms=3000,max_leg_skew_ms=1000)
    at = utc_string(NOW-timedelta(milliseconds=500))
    mw = dict(query=mq.model_dump(mode='json'),snapshot_id='synthetic-snapshot',feed='IBKR_LIVE',quotes=[dict(
        contract_id=l.contract.contract_id,bid='1.9',ask='2',bid_size=10,ask_size=10,as_of=at,received_at=at,
        provider='IBKR',feed='IBKR_LIVE',quality='EXECUTABLE',delta='0.5',gamma='0.01',vega_per_vol_point='0.2',theta_per_day='-0.1',
        iv_decimal='0.2',greeks_source='PROVIDER_MODEL',greeks_as_of=at,oi=100,oi_date=None) for l in spec.legs],missing_contract_ids=[],
        observed_at=utc_string(NOW),expires_at=utc_string(NOW+timedelta(milliseconds=2500)),capability_revision='synthetic',
        capability_status='IMPLEMENTED',executable=True,quality_reasons=[])
    market = OptionMarketEvidence(snapshot_hash=digest(mw),**mw)
    bindings = {b.leg_id:b for b in spec.bindings}
    native = OptionExecutionRequest(**dataclass_to_payload(scope),command_id='synthetic-open',client_order_id='synthetic-open',
        plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),authorization_ref='BROKER_PREVIEW_NO_EXECUTION_AUTHORITY',
        quote_snapshot_ref='NO_EXECUTABLE_QUOTE_ASSERTED',valid_until=utc_string(NOW+timedelta(seconds=30)),capability_revision='synthetic',
        groups=spec.groups,order_type='LMT',signed_limit=str(Decimal(spec.order_policy.entry_signed_limit)+Decimal(spec.order_policy.max_adverse_slippage)),
        tif='DAY',max_slippage='0',legs=tuple(OptionLegIntent(l.leg_id,BrokerOptionBinding('ibkr_paper','synthetic-adapter','paper',scope.account,
            l.contract.contract_id,bindings[l.leg_id].provider_contract_id,bindings[l.leg_id].local_symbol,'BOX',bindings[l.leg_id].qualified_at,
            bindings[l.leg_id].metadata_hash),'BUY' if l.ratio>0 else 'SELL','OPEN',abs(l.ratio)) for l in spec.legs))
    # Genuine shape of an unknown native commission response remains retained;
    # no OPEN commission is copied into the independently calculated CLOSE fee.
    costs = NativeOptionCostObservation.from_native(scope=scope,request_hash=option_request_hash(native),observed_at=utc_string(NOW),
        api_version='178',native_fields=dict(commission='1.7976931348623157e308',minCommission='1.7976931348623157e308',maxCommission='1.7976931348623157e308',commissionCurrency='USD'))
    preview = OrderPreview('BROKER_WHAT_IF',margin,costs.estimate_cash,'USD',(),utc_string(NOW),costs)
    config = IBKROptionFeeConfig(plan='PRO',monthly_contracts=0,routing='DIRECT',direct_venue='BOX',customer_class='PUBLIC_CUSTOMER',
        tax_rate='0',introducer_per_contract='0',introducer_per_order='0')
    profile = IBKROptionFeeProfileSource(context=spec.execution_target,profile_id=spec.execution_target.profile_id,
        profile_revision=7,connection_revision=2,config=config,config_hash=config_hash(config))
    qs = dict(legs=spec.legs,groups=spec.groups,trade_date='2026-11-16',penny=True,liquidity='REMOVE',auction='NONE',
        order_kind='SIMPLE' if len(spec.legs)==1 else 'COMPLEX',counterparty_class='PUBLIC_CUSTOMER',underlying_kind='ETF')
    opening = estimate(config,dict(qs,action='OPEN',attempts=1,premiums=[dict(leg_id=l.leg_id,premium='2' if l.ratio>0 else '1.9') for l in spec.legs]))
    closing = estimate(config,dict(qs,action='CLOSE',attempts=spec.order_policy.max_attempts,
        premiums=[dict(leg_id=l.leg_id,premium='1.9' if l.ratio>0 else '2') for l in spec.legs]))
    return dict(spec=spec,calendar=calendar,market=market,opening_request=dataclass_to_payload(native),opening_preview=dataclass_to_payload(preview),
        profile_source=profile,opening_fee_estimate=opening,closing_fee_estimate=closing)


@pytest.mark.parametrize('family',['LONG_CALL','LONG_STRADDLE','CALL_DEBIT_VERTICAL','CALL_CREDIT_VERTICAL'])
def test_exact_native_open_and_profile_both_sides_replay(golden,family):
    proof = NativeOpenProfileFeeEvidence(**sources(golden,family))
    result = proof.replay()
    assert result['method']=='NATIVE_OPEN_PROFILE_FEE_ESTIMATE' and result['certification'] is None
    assert result['as_of']=='2026-11-16T14:59:59.5Z'
    assert result['expires_at']=='2026-11-16T15:00:02.5Z'
    assert proof.opening_preview['estimated_fee_cash'] is None
    assert proof.closing_fee_estimate.query.action=='CLOSE' and proof.closing_fee_estimate.query.attempts==3
    policy = OptionEntryPolicyEvidence(**result,profile_fee_model=proof)
    assert OptionEntryPolicyEvidence.model_validate(policy.model_dump(mode='json'))==policy


def test_short_margin_is_still_required(golden):
    with pytest.raises((OptionDomainError,ValueError),match='NATIVE_MARGIN_UNAVAILABLE'):
        NativeOpenProfileFeeEvidence(**sources(golden,'CALL_DEBIT_VERTICAL',margin=None))


def test_paid_long_no_margin_does_not_create_short_margin(golden):
    proof = NativeOpenProfileFeeEvidence(**sources(golden,'LONG_CALL',margin=None))
    assert Decimal(proof.replay()['required_buying_power_bound'])>0


@pytest.mark.parametrize('change',['profile','scope','open_direction','open_price','premium','partial','research_quote','stale_quote','certified'])
def test_false_or_unknown_sources_never_admit(golden,change):
    raw=NativeOpenProfileFeeEvidence(**sources(golden)).model_dump(mode='json')
    if change=='profile':raw['profile_source']['config_hash']='a'*64
    elif change=='scope':raw['profile_source']['context']['expected_generation']+=1
    elif change=='open_direction':raw['opening_request']['legs'][0]['side']='SELL'
    elif change=='open_price':raw['opening_request']['signed_limit']='9'
    elif change=='premium':
        q=raw['opening_fee_estimate']['query'];q['premiums'][0]['premium']='3';raw['opening_fee_estimate']=estimate(raw['profile_source']['config'],q).model_dump(mode='json')
    elif change=='partial':
        config=raw['profile_source']['config'];config['tax_rate']=None;raw['profile_source']['config_hash']=config_hash(config)
        for k in ['opening_fee_estimate','closing_fee_estimate']:raw[k]=estimate(config,raw[k]['query']).model_dump(mode='json')
    elif change=='research_quote':raw['market']['executable']=False;raw['market']['snapshot_hash']=digest({k:v for k,v in raw['market'].items() if k!='snapshot_hash'})
    elif change=='stale_quote':
        raw['market']['quotes'][0]['as_of']='2026-11-16T14:59:50Z';raw['market']['snapshot_hash']=digest({k:v for k,v in raw['market'].items() if k!='snapshot_hash'})
    elif change=='certified':
        values=NativeOpenProfileFeeEvidence.model_validate(raw).replay();values['certification']='PAPER_CERTIFIED'
        with pytest.raises((OptionDomainError,ValueError)):
            OptionEntryPolicyEvidence(**values,profile_fee_model=raw)
        return
    with pytest.raises((OptionDomainError,ValueError)):
        NativeOpenProfileFeeEvidence.model_validate(raw)


def test_expiry_uses_original_native_source_not_calculation_receipt(golden):
    raw=sources(golden);p=raw['opening_preview'];p['observed_at']='2026-11-16T14:59:54Z'
    # Rebind a genuine-shaped old observation to the exact old native request.
    scope=market_scope(raw['spec'].execution_target);from ati_shared_sdk.common.options.paper_entry_model import _native
    n=_native(raw['opening_request'],OptionExecutionRequest)
    c=NativeOptionCostObservation.from_native(scope=scope,request_hash=option_request_hash(n),observed_at=p['observed_at'],api_version='178',native_fields=dict(commission='1',minCommission='1',maxCommission='1',commissionCurrency='USD'))
    p.update(estimated_fee_cash=c.estimate_cash,native_costs=dataclass_to_payload(c))
    with pytest.raises((OptionDomainError,ValueError),match='EXPOSURE_ESTIMATE_EXPIRED'):
        NativeOpenProfileFeeEvidence(**raw)


def test_plan_review_is_read_only_and_keeps_actual_quote_clocks(golden):
    raw=sources(golden)
    market=raw['market'].model_dump(mode='json')
    market['query']['purpose']='RESEARCH';market['executable']=False
    market['snapshot_hash']=digest({k:v for k,v in market.items() if k!='snapshot_hash'})
    proof=NativeOpenProfileFeeEvidence(**dict(raw,market=market,purpose='PLAN_REVIEW'))
    assert proof.purpose=='PLAN_REVIEW' and proof.replay()['as_of']=='2026-11-16T14:59:59.5Z'
    assert proof.market.executable is False
    # A caller cannot relabel this research observation as an entry proof.
    with pytest.raises((OptionDomainError,ValueError),match='PROFILE_FEE_QUOTE_INVALID'):
        NativeOpenProfileFeeEvidence(**dict(raw,market=market,purpose='ENTRY'))


def test_original_plan_quote_ttl_is_preserved_without_new_hardcoded_three_seconds(golden):
    raw=sources(golden)
    spec=raw['spec'].model_copy(update=dict(entry_policy=raw['spec'].entry_policy.model_copy(update=dict(max_quote_age_ms=2000))))
    raw['spec']=spec
    # Rebind the exact native request and actual raw cost observation to this
    # changed plan, without changing any quote or broker observation time.
    from ati_shared_sdk.common.options.paper_entry_model import _native
    n=_native(raw['opening_request'],OptionExecutionRequest)
    n=replace(n,plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')))
    raw['opening_request']=dataclass_to_payload(n)
    c=NativeOptionCostObservation.from_native(scope=market_scope(spec.execution_target),request_hash=option_request_hash(n),
        observed_at=utc_string(NOW),api_version='178',native_fields=dict(commission='1',minCommission='1',maxCommission='1',commissionCurrency='USD'))
    raw['opening_preview']=dataclass_to_payload(OrderPreview('BROKER_WHAT_IF','100',c.estimate_cash,'USD',(),utc_string(NOW),c))
    proof=NativeOpenProfileFeeEvidence(**raw)
    assert proof.replay()['expires_at']=='2026-11-16T15:00:01.5Z'


def test_higher_native_open_fee_is_not_discarded_or_copied_to_close(golden):
    raw=sources(golden)
    from ati_shared_sdk.common.options.paper_entry_model import _native
    n=_native(raw['opening_request'],OptionExecutionRequest)
    c=NativeOptionCostObservation.from_native(scope=market_scope(raw['spec'].execution_target),request_hash=option_request_hash(n),
        observed_at=utc_string(NOW),api_version='178',native_fields=dict(commission='3',minCommission='3',maxCommission='3',commissionCurrency='USD'))
    raw['opening_preview']=dataclass_to_payload(OrderPreview('BROKER_WHAT_IF','100','3','USD',(),utc_string(NOW),c))
    proof=NativeOpenProfileFeeEvidence(**raw)
    assert proof.replay()['opening_fee_cash']=='3'
    assert proof.replay()['closing_fee_cash']!='9'
    assert proof.replay()['closing_fee_cash']==proof.closing_fee_estimate.estimated_total_cash
