"""Synthetic native OPEN proofs; no broker, profile or execution side effects."""
from datetime import timedelta
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as N

import pytest
from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import NativeOptionCostObservation, OrderPreview, OptionExecutionRequest, option_request_hash

from ati_shared_sdk.common.options.canonical import digest, utc_string, utc_datetime
from ati_shared_sdk.common.options.entry_risk import OptionEntryPolicyEvidence, OptionEntryMetrics, OptionEntryRequest, _financial_metrics, assess_entry
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_reads import market_scope
from ati_shared_sdk.common.options.native_open_evidence import NativeOpenBrokerEvidence, build_native_open_policy, native_open_handoff_seconds
from ati_shared_sdk.common.options.paper_entry_model import _native
from ati_shared_sdk.common.options.reprice import opening_terms, OptionEntryReplacementTerms
from test_profile_fee_evidence import sources, NOW


def native_sources(golden, family='LONG_CALL', margin='100', fee=None):
    all_sources = sources(golden, family, margin)
    raw = {k: all_sources[k] for k in ('spec', 'calendar', 'opening_request', 'opening_preview')}
    if fee is not None:
        native = _native(raw['opening_request'], OptionExecutionRequest)
        costs = NativeOptionCostObservation.from_native(scope=market_scope(raw['spec'].execution_target),
            request_hash=option_request_hash(native), observed_at=utc_string(NOW), api_version='178',
            native_fields=dict(commission=fee, minCommission=fee, maxCommission=fee, commissionCurrency='USD'))
        raw['opening_preview'] = dataclass_to_payload(OrderPreview('BROKER_WHAT_IF', margin, fee, 'USD', (), utc_string(NOW), costs))
    return raw


def policy_for(raw, **kwargs):
    return build_native_open_policy(raw['spec'], raw['opening_request'], raw['opening_preview'], raw['calendar'], now=NOW, **kwargs)


@pytest.mark.parametrize('family', ['LONG_CALL', 'LONG_STRADDLE', 'CALL_DEBIT_VERTICAL', 'CALL_CREDIT_VERTICAL'])
def test_native_details_revision_is_distinct_from_economic_contract_hash(golden, family):
    raw = native_sources(golden, family, fee='1.2')
    native = _native(raw['opening_request'], OptionExecutionRequest)
    native = replace(native, legs=tuple(replace(leg, binding=replace(leg.binding,
        metadata_version='ib-details-' + digest(dict(canonical_id=leg.binding.canonical_id,
            broker_contract_id=leg.binding.broker_contract_id)))) for leg in native.legs))
    assert all(leg.binding.metadata_version != binding.metadata_hash
        for leg, binding in zip(native.legs, raw['spec'].bindings))
    costs = NativeOptionCostObservation.from_native(scope=market_scope(raw['spec'].execution_target),
        request_hash=option_request_hash(native), observed_at=utc_string(NOW), api_version='178',
        native_fields=dict(commission='1.2', minCommission='1.2', maxCommission='1.2', commissionCurrency='USD'))
    raw['opening_request'] = dataclass_to_payload(native)
    raw['opening_preview'] = dataclass_to_payload(OrderPreview('BROKER_WHAT_IF', '100', '1.2', 'USD', (), utc_string(NOW), costs))
    policy = policy_for(raw)
    assert policy.opening_fee_cash == '1.2'
    assert policy.native_open_model.opening_request == raw['opening_request']
    # The broker revision remains bound by the exact native request/cost hash.
    retained = policy.model_dump(mode='json')
    retained['native_open_model']['opening_request']['legs'][0]['binding']['metadata_version'] = 'changed-after-preview'
    with pytest.raises((OptionDomainError, ValueError, BrokerContractError)):
        OptionEntryPolicyEvidence.model_validate(retained)


@pytest.mark.parametrize('family', ['LONG_CALL', 'LONG_STRADDLE', 'CALL_DEBIT_VERTICAL', 'CALL_CREDIT_VERTICAL'])
@pytest.mark.parametrize('fee', [None, '1.2'])
def test_only_exact_native_open_required_unknown_closing_is_not_zero(golden, family, fee, monkeypatch):
    raw = native_sources(golden, family, fee=fee)
    # Running admission proof must not call either local estimator.
    monkeypatch.setattr('ati_shared_sdk.common.options.ibkr_fees.estimate', lambda *a, **k: pytest.fail('local fee calculation'))
    policy = policy_for(raw)
    assert policy.method == 'NATIVE_OPEN_BROKER_OBSERVED'
    assert policy.opening_fee_cash == fee and policy.closing_fee_cash is None
    assert policy.native_open_model.opening_preview['estimated_fee_cash'] == fee
    assert policy.certification is None
    assert policy.as_of == '2026-11-16T15:00:00Z' and policy.expires_at == '2026-11-16T15:00:30Z'
    assert OptionEntryPolicyEvidence.model_validate(policy.model_dump(mode='json')) == policy
    account = N(observation=N(option_buying_power='90000', cash_available='90000'))
    metrics = _financial_metrics(raw['spec'], policy, Decimal(raw['spec'].order_policy.entry_signed_limit), None, account)
    assert metrics['total_fee_bound_cash'] is None
    assert metrics['broker_reported_opening_fee_cash'] == fee
    assert metrics['fee_coverage'] == 'BROKER_OPEN_ESTIMATE_FUTURE_FEES_UNKNOWN'
    assert metrics['gross_max_loss_cash'] == metrics['max_loss_cash']
    full = OptionEntryMetrics(signed_entry_price=raw['spec'].order_policy.entry_signed_limit, **metrics,
        delta_shares='0', gamma_shares_per_dollar='0', vega_cash_per_vol_point='0', theta_cash_per_day='0')
    assert full.model_dump(mode='json')['broker_reported_opening_fee_cash'] == fee


def test_paid_long_native_margin_missing_is_gross_premium_not_fake_margin(golden):
    raw = native_sources(golden, margin=None)
    policy = policy_for(raw)
    assert policy.native_open_model.opening_preview['required_buying_power_cash'] is None
    assert policy.required_cash_bound == '93' and policy.required_buying_power_bound == '93'
    assert policy.opening_fee_cash is None and policy.closing_fee_cash is None


@pytest.mark.parametrize('family', ['CALL_DEBIT_VERTICAL', 'CALL_CREDIT_VERTICAL'])
def test_short_native_margin_missing_still_rejects(golden, family):
    with pytest.raises((OptionDomainError, ValueError), match='NATIVE_MARGIN_UNAVAILABLE'):
        policy_for(native_sources(golden, family, margin=None))


def test_reported_open_fee_is_never_copied_to_close_or_multiplied_for_future_attempts(golden):
    raw = native_sources(golden, margin=None, fee='1.2')
    policy = policy_for(raw)
    assert raw['spec'].order_policy.max_attempts == 3
    assert policy.required_cash_bound == '94.2' and policy.incremental_risk_cash_bound == '94.2'
    assert policy.opening_fee_cash == '1.2' and policy.closing_fee_cash is None


@pytest.mark.parametrize('change', ['price', 'scope', 'direction', 'rawfee', 'unbound_preview', 'local_source', 'qualified', 'certified', 'closing_fee', 'cash'])
def test_tampering_native_sources_or_replayed_policy_cannot_authorize(golden, change):
    raw = policy_for(native_sources(golden, fee='1')).model_dump(mode='json')
    proof = raw['native_open_model']
    if change == 'price': proof['opening_request']['signed_limit'] = '3'
    elif change == 'scope': proof['opening_request']['expected_generation'] += 1
    elif change == 'direction': proof['opening_request']['legs'][0]['side'] = 'SELL'
    elif change == 'rawfee': proof['opening_preview']['native_costs']['estimate_cash'] = '0'
    elif change == 'unbound_preview': proof['opening_preview'].pop('native_costs')
    elif change == 'local_source': proof['opening_preview']['source'] = 'LOCAL_ESTIMATE'
    elif change == 'qualified': proof['opening_request']['legs'][0]['binding']['qualified_at'] = '2026-11-16T15:00:01Z'
    elif change == 'certified': raw['certification'] = 'PAPER_CERTIFIED'
    elif change == 'closing_fee': raw['closing_fee_cash'] = '0'
    else: raw['required_cash_bound'] = '0'
    with pytest.raises((OptionDomainError, ValueError)):
        OptionEntryPolicyEvidence.model_validate(raw)


def test_native_five_second_age_cannot_be_renewed_by_builder(golden):
    raw = native_sources(golden)
    with pytest.raises(OptionDomainError, match='EXPOSURE_ESTIMATE_EXPIRED'):
        build_native_open_policy(raw['spec'], raw['opening_request'], raw['opening_preview'], raw['calendar'], now=NOW+timedelta(seconds=5))


def test_fixed_lmt_handoff_is_distinct_from_five_second_initial_source_window(golden):
    raw = native_sources(golden)
    policy = policy_for(raw)
    assert policy.as_of == utc_string(NOW)
    assert NOW+timedelta(seconds=6) < utc_datetime(policy.expires_at)
    assert not NOW+timedelta(seconds=30) < utc_datetime(policy.expires_at)
    assert native_open_handoff_seconds(raw['spec'], 'ENTRY') == 30
    # Retained handoff does not authorize a new assessment using an old source.
    for seconds in (5, 6, 30):
        with pytest.raises(OptionDomainError, match='EXPOSURE_ESTIMATE_EXPIRED'):
            build_native_open_policy(raw['spec'], raw['opening_request'], raw['opening_preview'], raw['calendar'], now=NOW+timedelta(seconds=seconds))
    review = policy_for(raw, purpose='PLAN_REVIEW')
    assert review.expires_at == utc_string(NOW+timedelta(seconds=5))


@pytest.mark.parametrize('trigger', ['underlying_trigger', 'closed_bar_trigger'])
def test_triggered_entry_keeps_original_five_second_handoff(golden, trigger):
    from ati_shared_sdk.common.options.models import OptionExecutionSpec
    from ati_shared_sdk.common.options.contract import content_hash
    raw = native_sources(golden)
    spec = raw['spec'].model_dump(mode='json')
    spec['entry_policy'][trigger] = dict(direction='AT_OR_ABOVE', level='700')
    if trigger == 'closed_bar_trigger':
        spec['entry_policy'][trigger].update(timeframe='1Min', confirmation_bars=1)
    raw['spec'] = OptionExecutionSpec.model_validate(spec)
    native = _native(raw['opening_request'], OptionExecutionRequest)
    native = replace(native, plan_hash=content_hash('OptionExecutionSpec', raw['spec'].model_dump(mode='json')))
    costs = NativeOptionCostObservation.from_native(scope=market_scope(raw['spec'].execution_target),
        request_hash=option_request_hash(native), observed_at=utc_string(NOW), api_version='178', native_fields={})
    raw['opening_request'] = dataclass_to_payload(native)
    raw['opening_preview'] = dataclass_to_payload(OrderPreview('BROKER_WHAT_IF', '100', None, 'USD', (), utc_string(NOW), costs))
    assert policy_for(raw).expires_at == utc_string(NOW+timedelta(seconds=5))


def test_review_is_retained_but_cannot_be_reused_as_entry(golden):
    policy = policy_for(native_sources(golden), purpose='PLAN_REVIEW')
    with pytest.raises(OptionDomainError, match='NATIVE_OPEN_REVIEW_ONLY'):
        assess_entry(N(spec=None, context=None, assessment_phase='ENTRY'), N(observation=N(recovery_context=None)),
            N(recovery_context=None), None, policy, now=NOW)


@pytest.mark.parametrize('method', ['NATIVE_OPEN_REGISTERED_FEES', 'NATIVE_OPEN_PROFILE_FEE_ESTIMATE'])
def test_local_fee_methods_are_history_backtest_only(method):
    with pytest.raises(OptionDomainError, match='LOCAL_FEE_MODEL_BACKTEST_ONLY'):
        assess_entry(N(spec=None, context=None, assessment_phase='ENTRY'), N(observation=N(recovery_context=None)),
            N(recovery_context=None), None, N(method=method,native_open_model=None), now=NOW)


@pytest.mark.parametrize('case', ['funds', 'bp', 'loss'])
def test_gross_and_reported_fees_do_not_bypass_existing_amount_limits(golden, case):
    raw = native_sources(golden, fee='1.2')
    policy = policy_for(raw)
    account = N(observation=N(option_buying_power='90000', cash_available='90000'))
    if case == 'funds': account.observation.cash_available = '90'
    elif case == 'bp': account.observation.option_buying_power = '90'
    else:
        raw['spec'] = raw['spec'].model_copy(update=dict(risk_policy=raw['spec'].risk_policy.model_copy(update=dict(max_loss_cash='90'))))
    with pytest.raises(OptionDomainError, match='ACCOUNT_BP_EXCEEDED|PLAN_RISK_LIMIT_EXCEEDED'):
        _financial_metrics(raw['spec'], policy, Decimal('0.91'), None, account)


def test_legacy_metric_json_remains_identical(golden):
    # Added optional fields must not rewrite older retained evidence hashes.
    wire = dict(signed_entry_price='1',entry_cashflow='-100',total_fee_bound_cash='2',max_loss_cash='102',
        required_cash='102',required_buying_power='102',incremental_max_loss_cash='102',assignment_cash_requirement='0',
        delta_shares='50',gamma_shares_per_dollar='1',vega_cash_per_vol_point='2',theta_cash_per_day='-1')
    assert OptionEntryMetrics.model_validate(wire).model_dump(mode='json') == wire


@pytest.mark.parametrize('fee', [None, '1.2'])
@pytest.mark.parametrize('replacement', [False, True])
def test_full_entry_assessment_accepts_only_native_open_and_retains_unknown_fees(golden, fee, replacement):
    from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability, OptionCapability
    raw = native_sources(golden, fee=fee)
    spec, policy = raw['spec'], policy_for(raw)
    request = OptionEntryRequest(context=spec.execution_target, spec=spec, command_id='synthetic-entry',
        round_id='synthetic-round', order_group_id='synthetic-group', intent_id='synthetic-intent')
    if replacement:
        terms = OptionEntryReplacementTerms(previous_group_id='synthetic-previous', reconciliation_hash='a'*64,
            remaining_groups=1, signed_limit='0.92', conservative_price='0.92', opening_attempts=2, prior_fee_bound_cash=None)
        request = request.model_copy(update=dict(replacement=terms))
    market = sources(golden)['market']
    shape = OptionShapeCapability('LONG_CALL', 'NATIVE', OptionCapability('IMPLEMENTED', (), ()), 1, 1, '0.01', False, False, False, False)
    market = market.model_copy(update=dict(execution_shape=dataclass_to_payload(shape)))
    account = N(complete=True, require_fresh=lambda _: None,
        observation=N(recovery_context=None, execution_target=spec.execution_target, as_of=utc_string(NOW),
            positions=[], option_buying_power='90000', cash_available='90000'), ownership=N(as_of=utc_string(NOW)))
    metrics = assess_entry(request, account, market, raw['calendar'], policy, now=NOW)
    assert metrics.total_fee_bound_cash is None and metrics.broker_reported_opening_fee_cash == fee
    assert metrics.gross_max_loss_cash == metrics.max_loss_cash == ('92' if replacement else '91')
    # Native/market timestamps remain in force; unknown fees grant no stale quote bypass.
    with pytest.raises(OptionDomainError, match='ENTRY_QUOTE_INVALID'):
        assess_entry(request, account, market, raw['calendar'], policy, now=NOW+timedelta(seconds=3))
    with pytest.raises(OptionDomainError, match='EXPOSURE_ESTIMATE_EXPIRED'):
        assess_entry(request, account, market, raw['calendar'], policy, now=NOW+timedelta(seconds=6))


def test_no_fee_fields_still_retains_request_binding_and_unknown_values(golden):
    raw = native_sources(golden)
    native = _native(raw['opening_request'], OptionExecutionRequest)
    costs = NativeOptionCostObservation.from_native(scope=market_scope(raw['spec'].execution_target),
        request_hash=option_request_hash(native), observed_at=utc_string(NOW), api_version='178', native_fields={})
    raw['opening_preview'] = dataclass_to_payload(OrderPreview('BROKER_WHAT_IF', '100', None, 'USD', (), utc_string(NOW), costs))
    policy = policy_for(raw)
    assert policy.opening_fee_cash is None
    assert policy.native_open_model.opening_preview['native_costs']['field_basis'] == 'IB_NO_COMMISSION_FIELDS'
    raw['opening_request']['command_id'] = 'another-synthetic-open'
    with pytest.raises((OptionDomainError, ValueError), match='NATIVE_OPEN_ORDER_MISMATCH'):
        policy_for(raw)


def test_genuine_requalification_retains_both_source_clocks_without_changing_plan(golden):
    raw = native_sources(golden)
    prior = raw['spec'].bindings[0].qualified_at
    native = _native(raw['opening_request'], OptionExecutionRequest)
    newer = '2026-11-16T14:59:59Z'
    native = replace(native, legs=tuple(replace(x, binding=replace(x.binding, qualified_at=newer)) for x in native.legs))
    costs = NativeOptionCostObservation.from_native(scope=market_scope(raw['spec'].execution_target),
        request_hash=option_request_hash(native), observed_at=utc_string(NOW), api_version='178', native_fields={})
    raw['opening_request'] = dataclass_to_payload(native)
    raw['opening_preview'] = dataclass_to_payload(OrderPreview('BROKER_WHAT_IF', '100', None, 'USD', (), utc_string(NOW), costs))
    proof = policy_for(raw).native_open_model
    assert proof.spec.bindings[0].qualified_at == prior
    assert proof.opening_request['legs'][0]['binding']['qualified_at'] == newer


def test_reprice_receipt_replay_preserves_unknown_fee_and_idempotent_terms(golden):
    spec = native_sources(golden)['spec']
    previous = N(action='OPEN', intent_id='synthetic-intent', order_group_id='synthetic-previous', signed_limit='0.91')
    receipt = N(previous_group=previous, request=N(purpose='OPEN_REPLACE'),
        reprice_request=N(new_signed_limit='0.92'), remaining_groups=1, receipt_hash='a'*64,
        orders=N(groups=[N(order_group=previous, dispatch_attempted=True)], opening_fills=[]))
    first = opening_terms(spec, receipt, prior_fee_bound_cash=None)
    second = opening_terms(spec, receipt, prior_fee_bound_cash=None)
    assert first == second and first.prior_fee_bound_cash is None and first.opening_attempts == 2
    wire = first.model_dump(mode='json')
    assert wire['prior_fee_bound_cash'] is None and OptionEntryReplacementTerms.model_validate(wire) == first
    from ati_shared_sdk.common.options.canonical import digest
    assert digest(wire) == digest(second.model_dump(mode='json'))
    # Legacy explicit/default zero remains byte-for-byte present in old terms.
    assert opening_terms(spec, receipt).model_dump(mode='json')['prior_fee_bound_cash'] == '0'


def test_plan_preparation_has_no_live_quote_or_future_fee_prerequisite(golden):
    from test_plan_preparation import inputs
    from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability, OptionCapability
    from ati_shared_sdk.common.options.plan_preparation import assess_preparation, PlanPreparationMetrics
    raw = native_sources(golden)
    spec, policy = raw['spec'], policy_for(raw, purpose='PLAN_REVIEW')
    request = OptionEntryRequest(context=spec.execution_target, spec=spec, command_id='synthetic-review',
        round_id='synthetic-round', order_group_id='synthetic-group', intent_id='synthetic-intent', assessment_phase='PLAN_REVIEW')
    caps = inputs(golden)[4]
    shape = OptionShapeCapability('LONG_CALL', 'NATIVE', OptionCapability('IMPLEMENTED', (), ()), 1, 1, '0.01', False, False, False, False)
    caps = replace(caps, scope=market_scope(spec.execution_target), observed_at=utc_string(NOW),
        expires_at=utc_string(NOW+timedelta(minutes=1)), shapes=(shape,))
    account = N(complete=True, require_fresh=lambda _: None,
        observation=N(execution_target=spec.execution_target, as_of=utc_string(NOW), positions=[],
            option_buying_power='90000', cash_available='90000'), ownership=N(as_of=utc_string(NOW)))
    metrics = assess_preparation(request, account, raw['calendar'], policy, dataclass_to_payload(caps), now=NOW)
    assert metrics.total_fee_bound_cash is None and metrics.broker_reported_opening_fee_cash is None
    assert metrics.gross_max_loss_cash == metrics.max_loss_cash == '93'
    assert PlanPreparationMetrics.model_validate(metrics.model_dump(mode='json')) == metrics


def test_legacy_preparation_metric_json_remains_identical():
    from ati_shared_sdk.common.options.plan_preparation import PlanPreparationMetrics
    wire = dict(max_loss_cash='102', total_fee_bound_cash='2', required_cash='102', required_buying_power='102',
        incremental_max_loss_cash='102', assignment_cash_requirement='0')
    assert PlanPreparationMetrics.model_validate(wire).model_dump(mode='json') == wire
