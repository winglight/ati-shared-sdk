import asyncio
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, Request

from ati_shared_sdk.common.audit_middleware import AuditHTTPMiddleware
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware


def audit_app(reporter):
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(AuditHTTPMiddleware, service="risk", reporter=reporter)

    @app.get("/internal/options/v1/protection-sessions/test")
    async def protection(request: Request):
        await request.body()
        raise RuntimeError("unexpected service failure")

    return app


@pytest.mark.asyncio
async def test_disconnected_body_read_is_correlated_without_a_server_error(caplog):
    reporter = Mock()
    app = audit_app(reporter)
    response_started = asyncio.Event()
    messages = []
    request_messages = iter([
        {"type": "http.request", "body": b"", "more_body": True},
        {"type": "http.disconnect"},
    ])

    async def receive():
        message = next(request_messages, None)
        if message is not None:
            return message
        await response_started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.start":
            response_started.set()

    await app({
        "type": "http", "method": "GET",
        "path": "/internal/options/v1/protection-sessions/test",
        "headers": [(b"x-request-id", b"request-disconnected")], "query_string": b"",
    }, receive, send)

    assert messages[0]["status"] == 499
    assert (b"x-request-id", b"request-disconnected") in messages[0]["headers"]
    event = reporter.emit_nowait.call_args.kwargs
    assert reporter.emit_nowait.call_count == 1
    assert event["level"] == "warn"
    assert event["correlation_id"] == "request-disconnected"
    assert event["params"]["status_code"] == 499
    assert event["params"]["failure_category"] == "client_disconnected"
    assert "Unhandled request exception" not in caplog.text


@pytest.mark.asyncio
async def test_unexpected_service_failure_still_audits_as_500():
    reporter = Mock()
    async with httpx.AsyncClient(base_url="http://risk", transport=httpx.ASGITransport(app=audit_app(reporter))) as client:
        response = await client.get("/internal/options/v1/protection-sessions/test")

    assert response.status_code == 500
    event = reporter.emit_nowait.call_args.kwargs
    assert event["level"] == "error"
    assert event["params"]["failure_category"] == "server_error"
