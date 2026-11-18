from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as N

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities, OptionCapability, OptionShapeCapability
from pydantic import ValidationError
import pytest

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest, OptionEntryPolicyEvidence, OptionEntryDecision
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.plan_preparation import assess_preparation, PlanPreparationDecision
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.semantics import structure_family


def inputs(golden):
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    now=utc_datetime('2026-10-05T14:00:00Z')
    request=OptionEntryRequest(context=spec.execution_target,spec=spec,command_id='prepare',round_id='not-a-round',
        order_group_id='not-an-order',intent_id='not-an-intent',assessment_phase='PLAN_REVIEW')
    family=structure_family([leg.model_dump(mode='json') for leg in spec.legs])
    yes=OptionCapability('IMPLEMENTED',(),())
    caps=OptionCapabilities(market_scope(spec.execution_target),'synthetic','1','fixture',
        '2026-10-05T14:00:00Z','2026-10-05T14:01:00Z',yes,yes,yes,yes,yes,yes,yes,yes,yes,yes,yes,('OPRA',),
        (OptionShapeCapability(family,'NATIVE',yes,len(spec.legs),4,'0.01',False,True,False,False),))
    policy=OptionEntryPolicyEvidence(context=spec.execution_target,plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        policy_id='synthetic',revision=1,source_ref='synthetic-explicit-policy',method='CERTIFIED_CONSERVATIVE',
        required_cash_bound='100',required_buying_power_bound='100',incremental_risk_cash_bound='100',assignment_cash_requirement='0',
        opening_fee_cash='2.6',closing_fee_cash='2.6',as_of='2026-10-05T14:00:00Z',expires_at='2026-10-05T20:00:00Z')
    account=N(complete=True,require_fresh=lambda _:None,capabilities=N(permits_structure=lambda _:True),
        observation=N(execution_target=spec.execution_target,option_buying_power='200000',cash_available='200000',
            as_of='2026-10-05T14:00:00Z',positions=[]),ownership=N(as_of='2026-10-05T14:00:00Z'))
    calendar=N(query=N(context=spec.execution_target,legs=spec.legs,bindings=spec.bindings,trade_date='2026-10-05'),
        reason_codes=[],entry_deadline='2026-10-05T19:30:00Z',due_at='2026-10-05T19:45:00Z',expires_at='2026-10-05T14:01:00Z')
    return request,account,calendar,policy,caps,now


def assess(values):
    request,account,calendar,policy,caps,now=values
    return assess_preparation(request,account,calendar,policy,dataclass_to_payload(caps),now=now)


def test_preparation_checks_fixed_cash_without_claiming_quotes_or_greeks(golden):
    values=inputs(golden)
    metrics=assess(values)
    assert metrics.total_fee_bound_cash=='5.2'
    assert not hasattr(metrics,'delta_shares') and not hasattr(metrics,'signed_entry_price')
    # This request cannot itself become a dispatch authorization or held claim.
    assert values[0].assessment_phase=='PLAN_REVIEW'
    assert all(key not in metrics.model_dump() for key in ('reservation_id','entry_authorization','market'))


def test_broker_structure_approval_is_not_a_preparation_gate(golden):
    values=inputs(golden)
    values[1].capabilities.permits_structure=lambda _:False
    assert assess(values).required_cash


def test_preparation_ignores_unrelated_account_completeness(golden):
    values=inputs(golden)
    values[1].complete=False
    assert assess(values).required_cash


@pytest.mark.parametrize('change,code',[
    ('entry','PLAN_PREPARATION_SCOPE_INVALID'),('fees','FEE_ESTIMATE_UNAVAILABLE'),
    ('cash','ACCOUNT_BP_EXCEEDED'),('risk','PLAN_RISK_LIMIT_EXCEEDED'),
    ('calendar','CALENDAR_UNAVAILABLE'),
    ('capability','CAPABILITY_EXPIRED'),('scope','EXECUTION_TARGET_CHANGED'),
    ('past','ENTRY_WINDOW_CLOSED'),('policy','EXPOSURE_POLICY_UNAVAILABLE'),
])
def test_preparation_cannot_bypass_current_scope_funding_or_deadlines(golden,change,code):
    request,account,calendar,policy,caps,now=inputs(golden)
    if change=='entry':
        request=request.model_copy(update=dict(assessment_phase='ENTRY'))
    elif change=='fees':
        policy=policy.model_copy(update=dict(closing_fee_cash=None))
    elif change=='cash':
        account.observation.cash_available='0'
    elif change=='risk':
        policy=policy.model_copy(update=dict(incremental_risk_cash_bound='999999'))
    elif change=='calendar':
        calendar.reason_codes=['MARKET_CLOSED']
    elif change=='capability':
        caps=replace(caps,observed_at='2026-10-05T13:58:00Z',expires_at='2026-10-05T13:59:59Z')
    elif change=='scope':
        caps=replace(caps,scope=replace(caps.scope,expected_generation=caps.scope.expected_generation+1))
    elif change=='past':
        now=now+timedelta(hours=6)
        account.observation.as_of=account.ownership.as_of='2026-10-05T20:00:00Z'
        calendar.expires_at='2026-10-05T21:00:00Z'
        policy=policy.model_copy(update=dict(expires_at='2026-10-05T21:00:00Z'))
    elif change=='policy':
        policy=policy.model_copy(update=dict(plan_hash='f'*64))
    with pytest.raises(OptionDomainError,match=code):
        assess((request,account,calendar,policy,caps,now))


def test_conditional_receipt_cannot_be_used_as_an_entry_decision():
    receipt=PlanPreparationDecision(request_hash='a'*64,prepared=False,reasons=['QUOTE_PENDING'],evidence=None)
    assert receipt.execution_authority is False
    with pytest.raises(ValidationError):
        OptionEntryDecision.model_validate(receipt.model_dump(mode='json'))
    changed=deepcopy(receipt.model_dump(mode='json'))
    changed['execution_authority']=True
    with pytest.raises(ValidationError):
        PlanPreparationDecision.model_validate(changed)
