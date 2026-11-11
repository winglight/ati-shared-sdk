from copy import deepcopy
from decimal import Decimal

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.economics import expiry_risk, execution_legs
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import EconomicLeg, OptionExitPolicy
from ati_shared_sdk.common.options.premium_income import cash_secured_put_collateral, income_exit_terms, income_leg_references
from ati_shared_sdk.common.options.semantics import structure_family
from ati_shared_sdk.common.options.exit_evaluator import ExitState, evaluate_exit

POLICY=dict(short_abs_delta=dict(min='0.2',max='0.35'),preferred_dte=45,min_credit_width_ratio=None,
    take_profit_fraction='0.5',stop_loss_credit_multiple='2',exit_dte=21,collateral_mode='FULL_CASH')


def put(golden):
    contract=deepcopy(golden['selection']['legs'][0]['contract'])
    contract.update(right='P',strike='600',expiry='2026-11-20')
    contract['contract_id']='opt_'+content_hash('CanonicalContract',contract)
    return EconomicLeg(leg_id='short',contract=contract,ratio=-1)


def test_cash_secured_topology_exact_cash_and_buy_to_close(golden):
    leg=put(golden)
    assert structure_family([leg.model_dump(mode='json')])=='CASH_SECURED_PUT'
    assert cash_secured_put_collateral([leg],3)==Decimal('180000')
    risk=expiry_risk([leg],entry_signed_price='-2',groups=3,total_fee_bound_cash='3.9')
    assert risk.max_loss_cash==Decimal('179403.9') and not risk.unbounded
    assert execution_legs([leg],'OPEN')[0].position_intent=='SELL_TO_OPEN'
    assert execution_legs([leg],'CLOSE')[0].position_intent=='BUY_TO_CLOSE'
    naked_call=leg.model_dump(mode='json');naked_call['contract']['right']='C'
    naked_call['contract']['contract_id']='opt_'+content_hash('CanonicalContract',naked_call['contract'])
    with pytest.raises(OptionDomainError,match='UNSUPPORTED_STRUCTURE'):structure_family([naked_call])


def test_income_signed_exits_and_earlier_deadline_do_not_invent_calendar(golden):
    leg=put(golden);now=utc_datetime('2026-10-06T14:30:00Z')
    terms=income_exit_terms(POLICY,entry_signed_price='-2',expiry=leg.contract.expiry,now=now,due_at='2026-11-20T00:00:00Z')
    assert terms==dict(initial_stop_value='-6',take_profit_value='-1',due_at='2026-10-30T04:00:00Z')
    refs=income_leg_references([leg],[dict(leg_id='short',entry='2',stop='3',take_profit='1')],terms)
    assert refs==[dict(leg_id='short',entry='2',stop='6',take_profit='1')]
    raw=deepcopy(golden['plan']['spec']['exit_policy'])
    raw.update(**terms,trailing_enabled=False,trailing_activation_profit=None,trailing_distance=None,rule=None,overnight='REVIEW_DAILY')
    policy=OptionExitPolicy.model_validate(raw)
    for value,reason in [('-1','TAKE_PROFIT'),('-6','STOP')]:
        decision=evaluate_exit(policy,ExitState(Decimal('-6')),now=now,liquidation_value=value,actual_entry_signed_premium='-2')
        assert decision.action=='CLOSE' and decision.reason==reason
    with pytest.raises(OptionDomainError,match='INCOME_EXIT_DEADLINE_PASSED'):
        income_exit_terms(POLICY,entry_signed_price='-2',expiry=leg.contract.expiry,now=utc_datetime(terms['due_at']),due_at=terms['due_at'])


def test_credit_stop_is_capped_by_width_and_reference_roles_remain_valid(golden):
    short=put(golden)
    wire=short.model_dump(mode='json');wire.update(leg_id='long',ratio=1)
    wire['contract']['strike']='595';wire['contract']['contract_id']='opt_'+content_hash('CanonicalContract',wire['contract'])
    long=EconomicLeg.model_validate(wire)
    policy=dict(POLICY,collateral_mode='DEFINED_RISK',min_credit_width_ratio='0.2')
    terms=income_exit_terms(policy,entry_signed_price='-2',expiry=short.contract.expiry,
        now=utc_datetime('2026-10-06T14:30:00Z'),due_at='2026-11-20T00:00:00Z',max_close_debit='5')
    assert terms['initial_stop_value']=='-5'
    refs=income_leg_references([long,short],[dict(leg_id='long',entry='1',stop='0.5',take_profit='1.5'),
        dict(leg_id='short',entry='3',stop='4',take_profit='2')],terms)
    assert sum(leg.ratio*Decimal(ref['stop']) for leg,ref in zip([long,short],refs))==Decimal('-5')
    assert sum(leg.ratio*Decimal(ref['take_profit']) for leg,ref in zip([long,short],refs))==Decimal('-1')
    assert cash_secured_put_collateral([long,short])==0


def test_entry_recomputes_full_cash_even_when_broker_policy_quotes_small_margin(golden):
    from types import SimpleNamespace as N
    from algo_trader_broker_sdk import dataclass_to_payload
    from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability, OptionCapability
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest, OptionEntryPolicyEvidence, assess_entry
    from ati_shared_sdk.common.options.models import OptionExecutionSpec, Quote
    leg=put(golden)
    raw=deepcopy(golden['plan']['spec']);raw['legs']=[leg.model_dump(mode='json')]
    binding=raw['bindings'][0];binding.update(leg_id='short',contract_id=leg.contract.contract_id,metadata_hash=digest(raw['legs'][0]['contract']))
    raw['bindings']=[binding];raw['order_policy']['entry_signed_limit']='-2'
    raw['exit_policy'].update(initial_stop_value='-6',take_profit_value='-1',rule=None)
    raw['risk_policy'].update(max_loss_cash='120000',max_bp_claim='120000',assignment_cash_bound='120000')
    spec=OptionExecutionSpec.model_validate(raw);target=spec.execution_target
    now=utc_datetime('2026-10-05T14:30:00Z');clock='2026-10-05T14:30:00Z'
    request=OptionEntryRequest(context=target,spec=spec,command_id='csp',round_id='round',order_group_id='group',intent_id='intent')
    policy=OptionEntryPolicyEvidence(context=target,plan_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        policy_id='synthetic-margin',revision=1,source_ref='synthetic-broker-what-if',method='BROKER_WHAT_IF',
        required_cash_bound='1000',required_buying_power_bound='1000',incremental_risk_cash_bound='1000',
        assignment_cash_requirement='0',opening_fee_cash='2',closing_fee_cash='3',as_of=clock,expires_at='2026-10-05T14:30:03Z')
    account=N(complete=True,require_fresh=lambda _:None,capabilities=N(permits_structure=lambda _:True),
        observation=N(recovery_context=None,execution_target=target,as_of=clock,positions=[],option_buying_power='200000',cash_available='120005'),ownership=N(as_of=clock))
    query=N(context=target,legs=spec.legs,bindings=spec.bindings,trade_date='2026-10-05',purpose='ENTRY')
    calendar=N(query=query,reason_codes=[],expires_at='2026-10-05T15:00:00Z',due_at='2026-10-05T20:00:00Z',
        entry_deadline='2026-10-05T19:30:00Z',calendar=dict(sessions=[dict(session_open_at='2026-10-05T13:30:00Z',broker_entry_cutoff_at='2026-10-05T19:30:00Z')]))
    quote=Quote(contract_id=leg.contract.contract_id,bid='2',ask='2.1',bid_size=10,ask_size=10,as_of=clock,received_at=clock,
        provider=target.broker,feed='opra',quality='EXECUTABLE',delta='-0.25',gamma='0.01',theta_per_day='-0.03',
        vega_per_vol_point='0.1',iv_decimal='0.2',greeks_source='SYNTHETIC',greeks_as_of=clock,oi=None,oi_date=None)
    shape=OptionShapeCapability('CASH_SECURED_PUT','NATIVE',OptionCapability('IMPLEMENTED',(),()),1,1,'0.01',False,False,False,False)
    market=N(recovery_context=None,query=query,executable=True,capability_status='IMPLEMENTED',expires_at='2026-10-05T14:30:03Z',quotes=[quote],feed='opra',execution_shape=dataclass_to_payload(shape))
    metrics=assess_entry(request,account,market,calendar,policy,now=now)
    assert metrics.required_cash=='120005' and metrics.assignment_cash_requirement=='120000'
    assert metrics.required_buying_power=='120000' and metrics.max_loss_cash=='119605'
    account.observation.cash_available='120004.99'
    with pytest.raises(OptionDomainError,match='ACCOUNT_BP_EXCEEDED'):assess_entry(request,account,market,calendar,policy,now=now)


def test_assigned_put_keeps_delivery_open_and_counts_stock_loss_and_all_fees(golden):
    from types import SimpleNamespace as N
    from ati_shared_sdk.common.options.models import Fill, FeeRevision, OptionExecutionSampleDetailsV2, OptionSelection
    from ati_shared_sdk.common.options.research_lifecycle import lifecycle_projection, validate_lifecycle_sample
    leg=put(golden)
    selection=deepcopy(golden['selection'])
    selection.update(legs=[leg.model_dump(mode='json')],structure='CASH_SECURED_PUT',premium_income_policy=POLICY)
    selection['content_hash']=content_hash('OptionSelection',selection)
    selection=OptionSelection.model_validate(selection)
    fill=deepcopy(golden['fills'][0]);fill.update(source='ALPACA',leg_id='short',contract_id=leg.contract.contract_id,
        side='SELL',contracts=1,price='2')
    fill=Fill.model_validate(fill)
    fee=deepcopy(golden['fees'][0]);fee.update(fill_id=fill.fill_id,fee_cash='1',status='FINAL')
    fee=FeeRevision.model_validate(fee)
    effect=dict(source='ALPACA_ACTIVITIES',activity_id=digest('assigned-csp'),revision=1,kind='ASSIGNMENT',
        effective_at=None,effective_date='2026-10-09',attributions=[dict(opening_fill_id=fill.fill_id,leg_id=leg.leg_id,
            contract_id=leg.contract.contract_id,signed_option_contracts_delta=1,delivered_shares=100,cash_delta='-60000')])
    raw=dict(sample_ref=dict(instance_id='instance',source_event_id='csp-round',revision=1,content_hash='a'*64),
        actual_fills=[fill.model_dump(mode='json')],fee_revisions=[fee.model_dump(mode='json')],interventions=[],
        lifecycle_effects=[effect],delivery_exits=[],delivery_reserved_shares=0,pending_delivery_exit=False)
    details=OptionExecutionSampleDetailsV2.model_validate(raw)
    projection=lifecycle_projection(details,selection,{fill.order_group_id:'OPEN'})
    assert projection.entry_cashflow==200 and projection.lifecycle_cashflow==-60000
    assert not any(projection.quantities.values()) and not projection.delivery_flat
    sample=N(option_exit_cashflow='0',lifecycle_cashflow='-60000',delivery_exit_cashflow='0',stock_fill_count=0,
        closed_stock_shares=0,status='CLOSED',net_pnl=None,closed_at=None,closed_ny_date='2026-10-09',opened_at=fill.effective_at)
    with pytest.raises(OptionDomainError,match='SAMPLE_NOT_FLAT'):validate_lifecycle_sample(sample,projection)
    raw['delivery_exits']=[dict(exit_id=digest('csp-stock-exit'),source=effect['source'],activity_id=effect['activity_id'],
        opening_fill_id=fill.fill_id,side='SELL',executions=[dict(fill_id='stock-close',broker_execution_id='native-stock-close',
            quantity=100,price='590',effective_at='2026-10-12T15:00:00Z',fee_cash='1',fee_status='FINAL')])]
    closed=lifecycle_projection(OptionExecutionSampleDetailsV2.model_validate(raw),selection,{fill.order_group_id:'OPEN'})
    assert closed.delivery_flat and closed.delivery_exit_cashflow==59000
    assert closed.fees_cash==2 and closed.net_cashflow==Decimal('-802')
