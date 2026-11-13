import logging

import httpx
import pytest

from ati_shared_sdk.common.risk_api import RiskServiceClient, RiskServiceUnavailable


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
async def test_probe_records_safe_transport_reason_and_stays_closed(caplog, failure):
    async def handler(request):
        raise failure("private-token-and-account-details", request=request)

    client = RiskServiceClient("http://risk:8103", transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RiskServiceUnavailable, match="Risk service is not ready"):
            await client.exit_summary()
    records = [r for r in caplog.records if getattr(r, "event", None) == "risk.readiness.probe_failed"]
    assert len(records) == 1
    assert records[0].reason == "transport_error"
    assert records[0].error_type == failure.__name__
    assert "private-token" not in str(records[0].__dict__)
    assert records[0].exc_info is None
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ok", "degraded"])
async def test_success_keeps_existing_health_contract_without_warning(caplog, status):
    async def handler(request):
        return httpx.Response(200, json={"status": status})

    client = RiskServiceClient("http://risk:8103", transport=httpx.MockTransport(handler))
    assert await client._probe_ready() is True
    assert not caplog.records
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("code,status,reason", [(503, "degraded", "http_error"), (200, "down", "unavailable_status")])
async def test_probe_distinguishes_upstream_rejection_without_logging_body(caplog, code, status, reason):
    async def handler(request):
        return httpx.Response(code, json={"status": status, "secret": "private-value"})

    client = RiskServiceClient("http://risk:8103", transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.WARNING):
        assert await client._probe_ready() is False
    record = caplog.records[-1]
    assert record.reason == reason
    assert "private-value" not in str(record.__dict__)
    await client.aclose()


@pytest.mark.asyncio
async def test_startup_failure_recovers_on_next_call_without_retrying_or_cached_success(caplog):
    healthy = False
    probes = 0
    business = 0

    async def handler(request):
        nonlocal probes, business
        if request.url.path == "/healthz":
            probes += 1
            if not healthy:
                raise httpx.ConnectError("starting", request=request)
            return httpx.Response(200, json={"status": "ok"})
        business += 1
        return httpx.Response(200, json={"items": []})

    client = RiskServiceClient("http://risk:8103", transport=httpx.MockTransport(handler))
    with pytest.raises(RiskServiceUnavailable):
        await client.exit_summary()
    assert (probes, business) == (1, 0)
    healthy = True
    result = await client.exit_summary()
    assert result.items == []
    assert (probes, business) == (2, 1)
    await client.aclose()


@pytest.mark.asyncio
async def test_probe_cancellation_propagates_without_diagnostic(caplog):
    import asyncio

    async def handler(request):
        raise asyncio.CancelledError()

    client = RiskServiceClient("http://risk:8103", transport=httpx.MockTransport(handler))
    with pytest.raises(asyncio.CancelledError):
        await client._probe_ready()
    assert not caplog.records
    await client.aclose()
