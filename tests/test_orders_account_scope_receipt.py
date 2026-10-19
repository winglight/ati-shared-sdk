from __future__ import annotations

import asyncio
import httpx
import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.orders_api import OrderServiceClient

SCOPE = {"schemaVersion": "account-order-history.v1", "adapter_id": "test_profile", "broker_account_id": "logical-a", "account_fingerprint": "a" * 64}
RESPONSE = {"items": [], "total": 0, "page": 1, "page_size": 50, "has_next": False}


def request(payload):
    async def scenario():
        def handle(req):
            return httpx.Response(200, json={"status": "ok"} if req.url.path == "/healthz" else payload)
        client = OrderServiceClient("http://synthetic-orders", transport=httpx.MockTransport(handle), retry_attempts=0)
        try:
            return await client.list_orders({})
        finally:
            await client.aclose()
    return asyncio.run(scenario())


def test_official_client_preserves_account_scope_receipt():
    result = request({**RESPONSE, "account_scope": SCOPE})
    assert result.account_scope.model_dump() == SCOPE
    assert result.model_dump()["account_scope"] == SCOPE


def test_official_client_keeps_legacy_missing_receipt_compatible():
    result = request(RESPONSE)
    assert result.total == 0 and result.items == [] and result.account_scope is None


@pytest.mark.parametrize("scope", [
    "bad", 123, [], {}, {**SCOPE, "broker_account_id": 123},
    {**SCOPE, "adapter_id": ""}, {**SCOPE, "account_fingerprint": "short"},
    {**SCOPE, "account_fingerprint": "g" * 64}, {**SCOPE, "schemaVersion": "unknown"},
    {**SCOPE, "account": "SYNTHETIC_ACCOUNT_MUST_NOT_APPEAR"},
])
def test_official_client_rejects_malformed_or_account_leaking_receipt(scope):
    with pytest.raises(ValidationError):
        request({**RESPONSE, "account_scope": scope})
