from __future__ import annotations

import pytest

from ati_shared_sdk.common.broker.client import BrokerRunnerClient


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
