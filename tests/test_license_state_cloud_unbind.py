from ati_shared_sdk.common.license_state import LocalLicenseManager, cloud_license_sync_enabled


def test_explicit_cloud_unbind_errors_are_matched_case_insensitively() -> None:
    for detail in (
        'cloud_request_failed:403:{"detail":"environment_inactive"}',
        'cloud_request_failed:404:{"detail":"Lease not found"}',
        'cloud_request_failed:404:{"detail":"environment not found"}',
    ):
        assert LocalLicenseManager._is_explicit_cloud_unbind_error(PermissionError(detail))


def test_unrelated_cloud_authorization_error_is_not_treated_as_unbind() -> None:
    error = PermissionError('cloud_request_failed:403:{"detail":"local_trading_not_licensed"}')

    assert LocalLicenseManager._is_explicit_cloud_unbind_error(error) is False


def test_bound_lease_sync_defaults_on_without_overriding_explicit_off(monkeypatch):
    monkeypatch.delenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", raising=False)
    authorization = {"enabled": True, "environment_id": "environment", "runtime_lease_id": "lease",
                     "runtime_access_token_present": True}
    state = {"environment_id": "environment", "runtime_lease": {"cloud_lease_id": "lease"},
             "cloud_authorization": authorization}
    assert cloud_license_sync_enabled(state)
    assert not cloud_license_sync_enabled()
    assert not cloud_license_sync_enabled({**state, "runtime_lease": {"cloud_lease_id": "other"}})
    assert not cloud_license_sync_enabled({**state, "cloud_authorization": {**authorization, "connector_managed": True}})
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "0")
    assert not cloud_license_sync_enabled(state)
