"""Recover an already-bound device with the running installation's Cloud lease."""

from __future__ import annotations

import json
import sys
from urllib.parse import urlsplit

import httpx

from .license_state import LocalLicenseManager


def recover_device(identity, manager, client):
    authorization = manager.delegated_authorization_context()
    snapshot, context = authorization["snapshot"], authorization["context"]
    if (not context["enabled"] or not identity["environmentId"]
            or snapshot.get("environment_id") != identity["environmentId"]
            or snapshot.get("install_id") != identity["installId"]
            or snapshot.get("machine_fingerprint_hash") != identity["fingerprint"]):
        raise ValueError("CURRENT_INSTALLATION_MISMATCH")

    prefix = "/cloud/local-execution/"
    response = client.get(prefix + "identity", headers={"Authorization": "Bearer " + identity["credential"]})
    if response.is_success:
        return None
    detail = response.json().get("detail") if response.status_code == 401 else None
    if not isinstance(detail, dict) or detail.get("code") != "DEVICE_BINDING_CHANGED":
        raise ValueError("DEVICE_RECOVERY_REQUIRES_CHANGED_BINDING")

    payload = {name: identity[name] for name in ("installId", "fingerprint", "proof")}
    token = context["runtime_access_token"]
    if token:
        response = client.post(prefix + "adopt", json=payload, headers={"Authorization": "Bearer " + token})
    if not token or response.status_code == 401:
        manager.renew_runtime_lease()
        renewed = manager.delegated_authorization_context()
        token = renewed["context"]["runtime_access_token"]
        if renewed["snapshot"].get("environment_id") != identity["environmentId"] or not token:
            raise ValueError("CURRENT_RUNTIME_LEASE_UNAVAILABLE")
        response = client.post(prefix + "adopt", json=payload, headers={"Authorization": "Bearer " + token})
    if not response.is_success:
        raise ValueError(f"DEVICE_RECOVERY_REJECTED_{response.status_code}")
    result = response.json()
    if result.get("environmentId") != identity["environmentId"] or not result.get("credential"):
        raise ValueError("DEVICE_RECOVERY_BINDING_MISMATCH")
    return {name: result[name] for name in ("credential", "environmentId", "generation", "expiresAt")}


def main():
    manager = LocalLicenseManager.default()
    gateway = manager.cloud_authorization_context()["gateway_url"]
    url = urlsplit(gateway)
    if url.scheme != "https" or url.username or url.password or url.query or url.fragment:
        raise ValueError("DEVICE_RECOVERY_REQUIRES_TLS")
    with httpx.Client(base_url=gateway, timeout=15) as client:
        json.dump(recover_device(json.load(sys.stdin), manager, client), sys.stdout)


if __name__ == "__main__":
    main()
