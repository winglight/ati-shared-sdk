import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.execution_settings import (
    AccountOrderSettings, DeploymentExecutionPreferences, ExecutionCapabilities,
    GlobalExecutionSettings, resolve_execution_settings, validate_account_execution_limits,
)


def resolve(account=None, **kwargs):
    return resolve_execution_settings(
        kwargs.pop('global_settings', GlobalExecutionSettings()),
        account or AccountOrderSettings(), account_id=kwargs.pop('account_id', 'account-test'), asset_class='STK', instrument_id='SPY',
        capabilities=kwargs.pop('capabilities', ExecutionCapabilities(
            orderTypes=['MKT', 'LMT'], timeInForce=['DAY', 'GTC'], defaultTimeInForce='DAY')),
        **kwargs,
    )


def test_inheritance_preserves_field_sources_and_deployment_scope():
    account = AccountOrderSettings.model_validate({
        'preferences': {'entryOrderType': 'LMT', 'timeInForce': 'GTC'},
        'assetRules': [
            {'ruleId': 'stocks', 'assetClass': 'STK', 'preferences': {'limitOffsetTicks': 2}},
            {'ruleId': 'spy', 'instrumentId': 'SPY', 'preferences': {'limitOffsetTicks': 3}},
        ],
    })
    result = resolve(account, deployment=DeploymentExecutionPreferences(exitOrderType='LMT'))
    assert result.preferences.limit_offset_ticks == 3
    assert result.preferences.entry_order_type == 'LMT'
    assert result.preferences.exit_order_type == 'LMT'
    assert result.preferences.time_in_force == 'GTC'
    assert result.sources['limitOffsetTicks'] == 'asset:spy'
    assert result.sources['entryOrderType'] == 'account'
    assert result.sources['exitOrderType'] == 'deployment'
    assert result.sources['quoteMaxAgeSeconds'] == 'global'


def test_defaults_and_fingerprint_are_deterministic_and_revision_sensitive():
    first = resolve()
    assert first.preferences.time_in_force == 'DAY'
    assert first.sources['timeInForce'] == 'global:broker_default'
    assert first.fingerprint == resolve().fingerprint
    assert first.fingerprint != resolve(account_revision=1).fingerprint
    assert first.fingerprint != resolve(account_id='another-account').fingerprint
    assert first.fingerprint != resolve(global_settings=GlobalExecutionSettings(requestTimeoutSeconds=20)).fingerprint


@pytest.mark.parametrize('preferences', [
    {'quoteMaxAgeSeconds': 31}, {'marketFallback': True},
])
def test_account_cannot_bypass_global_constraints(preferences):
    with pytest.raises(ValueError):
        resolve(AccountOrderSettings(preferences=preferences))


def test_broker_capability_mismatch_is_not_silently_substituted():
    with pytest.raises(ValueError, match='order type'):
        resolve(capabilities=ExecutionCapabilities(
            orderTypes=['LMT'], timeInForce=['DAY'], defaultTimeInForce='DAY'))
    with pytest.raises(ValueError, match='time-in-force'):
        resolve(AccountOrderSettings(preferences={'timeInForce': 'IOC'}))


@pytest.mark.parametrize('payload', [
    {'preferences': {'entryOrderType': None}},
    {'assetRules': [{'ruleId': 'both', 'assetClass': 'stock', 'instrumentId': 'SPY', 'preferences': {}}]},
    {'assetRules': [
        {'ruleId': 'a', 'assetClass': 'stock', 'preferences': {}},
        {'ruleId': 'b', 'assetClass': 'stock', 'preferences': {}},
    ]},
])
def test_ambiguous_or_invalid_account_configuration_rejected(payload):
    with pytest.raises(ValidationError):
        AccountOrderSettings.model_validate(payload)


def test_deployment_cannot_set_execution_safety_limits():
    with pytest.raises(ValidationError):
        DeploymentExecutionPreferences.model_validate({'marketFallback': True})


def test_save_validation_checks_unselected_asset_exceptions():
    account = AccountOrderSettings(assetRules=[{
        'ruleId': 'elsewhere', 'instrumentId': 'QQQ',
        'preferences': {'marketFallback': True},
    }])
    with pytest.raises(ValueError, match='fallback'):
        validate_account_execution_limits(GlobalExecutionSettings(), account)


def test_account_discovery_is_not_required_for_execution_settings():
    result = resolve(account_id=None)
    assert result.account_id is None
    assert result.preferences.entry_order_type == "MKT"
    assert result.preferences.time_in_force == "DAY"
    assert result.fingerprint == resolve(account_id=None).fingerprint
