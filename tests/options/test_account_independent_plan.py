"""Saved economics and account-scoped execution are distinct wire contracts."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.contract import SCHEMA, content_hash
from ati_shared_sdk.common.options.models import (
    LegacyPlanVersion, OptionExecutionSpec, OptionPlanSpec, PlanVersion, StartBasket,
)


def plan_spec(golden):
    execution = deepcopy(golden['plan']['spec'])
    execution.pop('execution_target')
    execution.pop('bindings')
    execution['protocol'] = 'option-plan/1.0'
    return execution


def test_saved_plan_contract_cannot_contain_account_or_provider_bindings(golden):
    spec = plan_spec(golden)
    parsed = OptionPlanSpec.model_validate(spec)
    assert parsed.model_dump(mode='json') == spec
    assert 'execution_target' not in SCHEMA['$defs']['OptionPlanSpec']['properties']
    assert 'bindings' not in SCHEMA['$defs']['OptionPlanSpec']['properties']
    for field in ('execution_target', 'bindings'):
        with pytest.raises(ValidationError):
            OptionPlanSpec.model_validate({**spec, field: golden['plan']['spec'][field]})
    wrapped = {**golden['plan'], 'spec': spec}
    wrapped['content_hash'] = content_hash('OptionPlanSpec', spec)
    assert content_hash('PlanVersion', wrapped) == wrapped['content_hash']
    assert PlanVersion.model_validate(wrapped).spec == parsed


def test_same_economic_plan_binds_to_separate_connections_without_changing_plan(golden):
    plan = OptionPlanSpec.model_validate(plan_spec(golden))
    frozen = plan.model_dump(mode='json')
    saved_hash = content_hash('OptionPlanSpec', frozen)
    runtime_hashes = []
    for account, generation in [('paper-a', 7), ('paper-a', 8), ('paper-b', 1)]:
        runtime = {**frozen, 'protocol': 'option-execution/1.0',
                   'execution_target': {**golden['plan']['spec']['execution_target'],
                                        'account_id': account, 'expected_generation': generation},
                   'bindings': [{**binding, 'generation': generation}
                                for binding in golden['plan']['spec']['bindings']]}
        checked = OptionExecutionSpec.model_validate(runtime).model_dump(mode='json')
        runtime_hashes.append(content_hash('OptionExecutionSpec', checked))
        checked.pop('execution_target')
        checked.pop('bindings')
        checked['protocol'] = 'option-plan/1.0'
        assert checked == frozen
    assert len(set(runtime_hashes)) == 3
    assert plan.model_dump(mode='json') == frozen
    assert content_hash('OptionPlanSpec', frozen) == saved_hash


@pytest.mark.parametrize('mutation', ['missing_scope', 'stale_binding', 'foreign_binding'])
def test_execution_contract_still_requires_exact_scoped_bindings(golden, mutation):
    execution = deepcopy(golden['plan']['spec'])
    if mutation == 'missing_scope':
        execution.pop('execution_target')
    elif mutation == 'stale_binding':
        execution['bindings'][0]['generation'] += 1
    else:
        execution['bindings'][0]['profile_id'] = 'another-profile'
    with pytest.raises(ValidationError):
        OptionExecutionSpec.model_validate(execution)


@pytest.mark.parametrize('mutation', ['over_quantity', 'uncovered_short', 'bad_deadline'])
def test_account_independence_preserves_economic_and_exit_validation(golden, mutation):
    spec = plan_spec(golden)
    if mutation == 'over_quantity':
        spec['groups'] = 100
    elif mutation == 'uncovered_short':
        spec['legs'] = [leg for leg in spec['legs'] if leg['ratio'] < 0]
    else:
        spec['exit_policy']['due_at'] = spec['entry_policy']['valid_from']
    with pytest.raises(ValidationError):
        OptionPlanSpec.model_validate(spec)


def test_legacy_records_require_explicit_legacy_validation(golden):
    legacy = LegacyPlanVersion.model_validate(golden['plan'])
    assert legacy.model_dump(mode='json') == golden['plan']
    assert content_hash('LegacyPlanVersion', golden['plan']) == golden['plan']['content_hash']
    with pytest.raises(ValidationError):
        PlanVersion.model_validate(golden['plan'])
    changed = deepcopy(golden['plan'])
    changed['spec']['execution_target']['account_id'] = 'another-account'
    with pytest.raises(ValidationError, match='CONTENT_HASH_CONFLICT'):
        LegacyPlanVersion.model_validate(changed)


def test_start_can_omit_client_execution_target_but_legacy_target_is_still_typed(golden):
    body = dict(expected_version=2, plan_hash=content_hash('OptionPlanSpec', plan_spec(golden)),
                trade_date=golden['plan']['spec']['entry_policy']['trade_date'])
    assert StartBasket.model_validate(body).model_dump(mode='json') == body
    target = golden['plan']['spec']['execution_target']
    assert StartBasket.model_validate({**body, 'execution_target': target}).execution_target.account_id == target['account_id']
    with pytest.raises(ValidationError):
        StartBasket.model_validate({**body, 'execution_target': {'account_id': 'untyped'}})


def test_model_terms_pin_economics_then_require_explicit_execution_repin(golden):
    from ati_shared_sdk.common.options.errors import OptionDomainError
    from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy, MODEL_ENTRY_VERSION
    spec = plan_spec(golden)
    spec['algorithm_versions']['entry'] = MODEL_ENTRY_VERSION
    spec['order_policy']['max_adverse_slippage'] = '0'
    pin = dict(template_id='model-T05', version=1, kind='PRICING', content_hash='a' * 64)
    spec['template_pins'].append(pin)
    plan = OptionPlanSpec.model_validate(spec)
    terms = OptionModelEntryPolicy(spec_hash=content_hash('OptionPlanSpec', spec),
        template_pin=pin, kind='T05', target_at=spec['exit_policy']['due_at'], adverse_buffer='0',
        profit_cap=dict(target_prices=['603'], iv_shift_decimal='0', minimum_profit_cash='10',
            round_trip_fee_bound_cash='7.8', exit_spread_bound_cash='2', cash_basis='TOTAL_GROUPS'))
    terms.check_spec(plan)
    changed = OptionPlanSpec.model_validate({**spec, 'groups': 1})
    with pytest.raises(OptionDomainError, match='MODEL_POLICY_CHANGED'):
        terms.check_spec(changed)
    execution = OptionExecutionSpec.model_validate({**spec, 'protocol': 'option-execution/1.0',
        'execution_target': golden['plan']['spec']['execution_target'],
        'bindings': golden['plan']['spec']['bindings']})
    with pytest.raises(OptionDomainError, match='MODEL_POLICY_CHANGED'):
        terms.check_spec(execution)
    rebound = terms.model_copy(update={'spec_hash': content_hash('OptionExecutionSpec', execution.model_dump(mode='json'))})
    rebound.check_spec(execution)
