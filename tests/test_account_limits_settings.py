"""Account settings are not a projection of runtime admission ceilings."""
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate, AccountLimitsView
from ati_shared_sdk.common.options.errors import OptionDomainError

TARGET = dict(broker='ALPACA', environment='PAPER', account_id='test-account',
              profile_id='test-profile', expected_generation=3)


def update(**changes):
    return AccountLimitsUpdate(**(dict(context=TARGET, command_id='test-save', actor='owner',
        expected_version=0, max_open_risk_cash='0', bp_limit_cash='12345.125') | changes))


def test_first_setup_has_no_invented_amounts_or_budget():
    value = AccountLimitsView(context=TARGET, resource_version=0, configured=False,
        updated_by=None, updated_at=None, as_of='2026-10-28T11:00:00Z')
    assert value.max_open_risk_cash is value.bp_limit_cash is None
    assert value.server_max_open_risk_cash is value.server_bp_limit_cash is None
    assert value.open_risk_cash is value.claimed_risk_cash is value.claimed_bp_cash is None
    assert value.budget_available is False
    assert AccountLimitsView.model_validate(value.model_dump(mode='json')) == value


def test_zero_and_explicit_amounts_are_preserved():
    assert update().max_open_risk_cash == '0'
    assert update(max_open_risk_cash='10000000.123456789012').max_open_risk_cash == '10000000.123456789012'


@pytest.mark.parametrize('amount', ['-1', 'NaN', 'Infinity', '-Infinity', '1e99', '0.0000000000001'])
def test_invalid_amounts_fail(amount):
    with pytest.raises((ValidationError, OptionDomainError)):
        update(max_open_risk_cash=amount)


@pytest.mark.parametrize("configured", [False, True])
def test_old_view_receipts_remain_readable(configured):
    value = AccountLimitsView(context=TARGET, resource_version=int(configured), configured=configured,
        max_open_risk_cash='10', bp_limit_cash='20', server_max_open_risk_cash='100',
        server_bp_limit_cash='100', open_risk_cash='0', claimed_risk_cash='0',
        claimed_bp_cash='0', updated_by='owner', updated_at='2026-10-28T11:00:00Z',
        as_of='2026-10-28T11:00:00Z')
    assert value.max_open_risk_cash == '10'
    assert value.budget_available is False
    assert value.configured is configured
