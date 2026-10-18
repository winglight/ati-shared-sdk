import json
from dataclasses import asdict
from types import MappingProxyType
from unittest.mock import AsyncMock

import httpx
import pytest

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.risk_api import (
    RiskServiceClient,
    RiskServiceResponseError,
    RiskServiceUnavailable,
)


SIGNAL_FIELDS = (
    "signal_action",
    "signal_side",
    "signal_route_key",
    "signal_route_episode_id",
    "owner_route_key",
    "entry_route_episode_id",
    "signal_batch_id",
    "signal_spec_key",
)


def test_position_risk_context_signal_fields_are_optional():
    context = PositionRiskContext("MNQ", 1.0, 20000.0)

    assert (context.symbol, context.quantity, context.avg_cost) == ("MNQ", 1.0, 20000.0)
    assert context.is_bar_close is False
    assert context.confirmed_timeframes == ()
    assert all(getattr(context, name) is None for name in SIGNAL_FIELDS)


def test_position_risk_context_preserves_signal_and_owner_routes():
    metadata = dict(
        signal_action="EXIT",
        signal_side="LONG",
        signal_route_key="exit-route",
        signal_route_episode_id="exit-episode",
        owner_route_key="entry-route",
        entry_route_episode_id="entry-episode",
        signal_batch_id="batch-123",
        signal_spec_key=("workflow-123", "strategy-123", "spec-hash-123"),
    )
    context = PositionRiskContext("MNQ", 1.0, 20000.0, **metadata)

    assert {name: asdict(context)[name] for name in SIGNAL_FIELDS} == metadata


@pytest.mark.asyncio
async def test_evaluate_strategy_signals_posts_batch_and_returns_mapping():
    payload = MappingProxyType(
        {"symbol": "MNQ", "signals": [{"action": "EXIT", "route_key": "exit-route"}]}
    )
    expected = {"events": [], "evaluated": 1, "extra": {"route_key": "exit-route"}}
    calls = []

    async def handler(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        calls.append(request)
        return httpx.Response(200, json=expected)

    client = RiskServiceClient("http://risk", transport=httpx.MockTransport(handler))
    try:
        assert await client.evaluate_strategy_signals(payload) == expected
        assert len(calls) == 1
        assert calls[0].method == "POST"
        assert calls[0].url.path == "/risk/evaluate/strategy-signals"
        assert json.loads(calls[0].content) == dict(payload)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("evaluation_retries", [0, 2])
async def test_evaluate_strategy_signals_uses_evaluation_retry_budget(evaluation_retries):
    attempts = 0

    async def handler(request):
        nonlocal attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        attempts += 1
        raise httpx.ConnectError("offline test", request=request)

    client = RiskServiceClient(
        "http://risk",
        transport=httpx.MockTransport(handler),
        retry_attempts=5,
        evaluation_retry_attempts=evaluation_retries,
        retry_backoff=0,
    )
    try:
        with pytest.raises(RiskServiceUnavailable):
            await client.evaluate_strategy_signals({"signals": []})
        assert attempts == evaluation_retries + 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, [], "invalid"])
async def test_evaluate_strategy_signals_requires_mapping_response(response):
    client = RiskServiceClient("http://risk")
    client._request = AsyncMock(return_value=response)

    with pytest.raises(RiskServiceResponseError, match="invalid strategy signals") as error:
        await client.evaluate_strategy_signals({"signals": []})

    assert error.value.status_code == 502


@pytest.mark.asyncio
async def test_evaluate_strategy_signals_rejects_empty_http_response():
    async def handler(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(204)

    client = RiskServiceClient("http://risk", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(RiskServiceResponseError) as error:
            await client.evaluate_strategy_signals({"signals": []})
        assert error.value.status_code == 502
    finally:
        await client.aclose()
