from __future__ import annotations

import pytest
import httpx

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.errors import BrokerOrderError


@pytest.mark.asyncio
async def test_prepared_account_context_is_sent_as_transport_headers(monkeypatch):
    client = BrokerRunnerClient(object())
    calls = []

    async def fake_post(path, payload, *, headers=None):
        calls.append((path, payload, headers))
        return {'schemaVersion': 'broker-order-update.v2'}

    monkeypatch.setattr(client, '_post', fake_post)
    await client.place_order_v2({'commandId': 'one'}, execution_context={'profileId': 'profile-A', 'accountId': 'account-A'})
    assert calls == [('/broker/v2/orders', {'commandId': 'one'}, {
        'X-Expected-Profile-Id': 'profile-A', 'X-Expected-Account-Id': 'account-A',
    })]


@pytest.mark.asyncio
async def test_submission_timeout_is_unknown_outcome_and_keeps_configured_timeout(monkeypatch):
    client = BrokerRunnerClient(object())
    calls = []

    async def fake_post(path, payload, *, timeout=None):
        calls.append(timeout)
        raise httpx.ReadTimeout('response lost')

    monkeypatch.setattr(client, '_post', fake_post)
    with pytest.raises(BrokerOrderError) as caught:
        await client.place_order_v2({'commandId': 'one'}, timeout=7)
    assert caught.value.code == 'broker_order_outcome_unknown'
    assert calls == [7], 'never retry a submission whose outcome is unknown'


@pytest.mark.asyncio
async def test_broker_runner_client_routes_v2_submit_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]
    calls: list[tuple[str, dict[str, object]]] = []

    async def fake_post(path: str, payload: dict[str, object]) -> dict[str, object]:
        calls.append((path, payload))
        return {"schemaVersion": "broker-order-update.v2"}

    monkeypatch.setattr(client, "_post", fake_post)

    submitted = await client.place_order_v2({"commandId": "submit-1"})
    cancelled = await client.cancel_order_v2({"commandId": "cancel-1"})

    assert submitted["schemaVersion"] == "broker-order-update.v2"
    assert cancelled["schemaVersion"] == "broker-order-update.v2"
    assert calls == [
        ("/broker/v2/orders", {"commandId": "submit-1"}),
        ("/broker/v2/orders/cancel", {"commandId": "cancel-1"}),
    ]


@pytest.mark.asyncio
async def test_broker_runner_client_scopes_multi_target_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BrokerRunnerClient(object())  # type: ignore[arg-type]
    calls: list[tuple[str, dict[str, object | None]]] = []

    async def fake_get(
        path: str, *, params: dict[str, object | None] | None = None
    ) -> object:
        calls.append((path, dict(params or {})))
        return {} if path.endswith("reconciliation") else []

    monkeypatch.setattr(client, "_get", fake_get)
    execution_target = "okx-perpetual-demo-paper-1"
    market_target = "okx-perpetual-demo-market-1"

    await client.reconcile_v2(execution_target)
    await client.market_metadata_v2(execution_target)
    await client.market_data_objects_v1(market_target)
    await client.position_risk_v1(execution_target)
    await client.funding_ledger_v1(execution_target)

    assert calls == [
        ("/broker/v2/reconciliation", {"executionTargetId": execution_target}),
        ("/broker/v2/market-metadata", {"executionTargetId": execution_target}),
        ("/broker/v2/market-data-objects", {"marketDataTargetId": market_target}),
        ("/broker/v2/position-risk", {"executionTargetId": execution_target}),
        ("/broker/v2/funding-ledger", {"executionTargetId": execution_target}),
    ]
