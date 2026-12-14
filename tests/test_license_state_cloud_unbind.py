from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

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


@pytest.mark.parametrize("active_environment", [True, False])
def test_expired_runtime_bearer_recovers_only_the_existing_bound_lease(monkeypatch, active_environment):
    monkeypatch.setenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "1")
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(hours=6)).isoformat()
    state = {
        "license_state": "active",
        "environment_id": "existing-environment",
        "runtime_lease": {"cloud_lease_id": "existing-lease"},
        "cloud_authorization": {
            "enabled": True,
            "session_token": "stored-owner-session",
            "runtime_access_token": "rejected-runtime",
            "runtime_access_token_expires_at": expires_at,
        },
    }
    manager = LocalLicenseManager(redis_client=Mock())

    def save_state(_, updated):
        nonlocal state
        state = updated
        return state

    monkeypatch.setattr(LocalLicenseManager, "load_state", lambda _: state)
    monkeypatch.setattr(LocalLicenseManager, "save_state", save_state)
    calls = []

    def request(_, method, path, *, session_token, runtime_access_token=None, **kwargs):
        calls.append((method, path, runtime_access_token))
        if runtime_access_token:
            raise PermissionError("cloud_request_failed:401:Not authenticated")
        assert session_token == "stored-owner-session"
        if method == "GET":
            return {"items": [{"id": "existing-environment" if active_environment else "other-environment",
                               "status": "active"}]}
        return {
            "lease": {"id": "existing-lease", "environmentId": "existing-environment", "expiresAt": expires_at},
            "runtimeToken": "rotated-runtime",
            "runtimeTokenExpiresAt": expires_at,
        }

    monkeypatch.setattr(LocalLicenseManager, "_cloud_request", request)
    checked = manager.revalidate_cloud_binding()
    assert bool(checked["environment_id"]) == active_environment
    assert calls == [
        ("GET", "/cloud/me/local-environments", "rejected-runtime"),
        ("GET", "/cloud/me/local-environments", None),
    ]
    if not active_environment:
        assert checked["license_state"] == "unbound"
        assert manager.renew_runtime_lease()["environment_id"] is None
        assert len(calls) == 2
        return

    renewed = manager.renew_runtime_lease()
    renew_path = "/cloud/license/runtime-lease/existing-lease/renew"
    assert calls[2:] == [
        ("POST", renew_path, "rejected-runtime"),
        ("GET", "/cloud/me/local-environments", None),
        ("POST", renew_path, None),
    ]
    assert renewed["runtime_lease"]["cloud_lease_id"] == "existing-lease"
    assert manager.cloud_authorization_context()["runtime_access_token"] == "rotated-runtime"
