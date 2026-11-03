"""Local availability must neither fabricate a paid grant nor leak Cloud identity."""
import pytest
from ati_shared_sdk.common import license_state
from ati_shared_sdk.common.local_access import local_capability_available


def test_new_installation_has_no_fabricated_subscription():
    state = license_state._default_state(install_secret='synthetic-install')
    assert state['license_state'] == 'unbound'
    assert state['subscription']['plan_code'] is None
    assert state['subscription']['status'] == 'inactive'
    assert state['runtime_lease'] is None
    assert state['cloud_authorization']['enabled'] is False


@pytest.mark.parametrize('status', ['unbound', 'expired_hard', 'revoked'])
def test_cloud_status_cannot_stop_local_runtime_or_grant_studio(status):
    state = license_state._default_state(install_secret='synthetic-install')
    state.update(license_state=status, activation_required=True)
    refreshed = license_state._refresh_expiration_state(state)
    assert refreshed['activation_required'] is False
    assert refreshed['runtime_lease'] is None
    assert refreshed['subscription']['plan_code'] is None
    assert license_state.LocalLicenseManager.is_service_allowed('orders')
    assert license_state.LocalLicenseManager.is_service_allowed('service-watchdog')
    assert not license_state.LocalLicenseManager.is_service_allowed('strategy_studio')
    assert local_capability_available('local_trading.enabled')
    assert not local_capability_available('studio.strategy_research_mcp.enabled')


def test_unbound_connection_never_forwards_stored_or_environment_credentials(monkeypatch):
    monkeypatch.setattr(license_state, 'default_cloud_session_token', lambda: 'synthetic-environment-token')
    state = {'cloud_authorization': {'enabled': False, 'session_token': 'stale-synthetic-session',
        'runtime_access_token': 'stale-synthetic-runtime'}}
    context = license_state.LocalLicenseManager._cloud_context_from_state(state)
    assert context['headers'] == {}
    assert not context['session_token'] and context['runtime_access_token'] is None
    # Even a configured environment session must not implicitly pair a new install.
    manager = object.__new__(license_state.LocalLicenseManager)
    monkeypatch.setattr(license_state.LocalLicenseManager, 'load_state', lambda self: {'cloud_authorization': {'enabled': True}})
    assert manager.cloud_authorization_context()['headers'] == {}
