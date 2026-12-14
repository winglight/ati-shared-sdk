from unittest.mock import Mock

import httpx
import pytest

from ati_shared_sdk.common.local_device_recovery import recover_device


def test_restore_requires_original_installation_and_returns_only_device_receipt():
    identity = {"environmentId": "environment", "installId": "installation", "fingerprint": "a" * 64,
                "proof": "synthetic-proof", "credential": "old-device-credential"}
    manager = Mock()
    initial = {"snapshot": {"environment_id": "environment", "install_id": "installation",
                            "machine_fingerprint_hash": "a" * 64},
               "context": {"enabled": True, "runtime_access_token": "old-runtime-bearer"}}
    renewed = {**initial, "context": {"enabled": True, "runtime_access_token": "new-runtime-bearer"}}
    manager.delegated_authorization_context.side_effect = [initial, renewed]
    calls = []
    receipt = {"environmentId": "environment", "generation": "new-generation",
               "credential": "recovered-device", "expiresAt": 123}

    def respond(request):
        calls.append((request.url.path, request.headers["Authorization"]))
        if request.url.path.endswith("/identity"):
            return httpx.Response(401, json={"detail": {"code": "DEVICE_BINDING_CHANGED"}})
        if request.headers["Authorization"] == "Bearer old-runtime-bearer":
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer new-runtime-bearer"
        return httpx.Response(200, json={**receipt, "tradingGrant": {"runtimeToken": "never-forward"}})

    with httpx.Client(base_url="https://gateway.test", transport=httpx.MockTransport(respond)) as client:
        assert recover_device(identity, manager, client) == receipt
    manager.renew_runtime_lease.assert_called_once_with()
    assert calls == [
        ("/cloud/local-execution/identity", "Bearer old-device-credential"),
        ("/cloud/local-execution/adopt", "Bearer old-runtime-bearer"),
        ("/cloud/local-execution/adopt", "Bearer new-runtime-bearer"),
    ]


def test_explicit_device_revocation_is_not_recovered():
    manager = Mock()
    manager.delegated_authorization_context.return_value = {
        "snapshot": {"environment_id": "environment", "install_id": "install", "machine_fingerprint_hash": "hash"},
        "context": {"enabled": True, "runtime_access_token": "valid-runtime"},
    }
    identity = {"environmentId": "environment", "installId": "install", "fingerprint": "hash",
                "proof": "proof", "credential": "revoked"}
    client = Mock()
    client.get.return_value = httpx.Response(401, json={"detail": {"code": "DEVICE_AUTHENTICATION_REQUIRED"}})
    with pytest.raises(ValueError, match="DEVICE_RECOVERY_REQUIRES_CHANGED_BINDING"):
        recover_device(identity, manager, client)
    client.post.assert_not_called()
    manager.renew_runtime_lease.assert_not_called()
