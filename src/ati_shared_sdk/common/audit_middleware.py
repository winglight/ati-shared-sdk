"""HTTP request middleware that emits audit events to watchdog collector."""

from __future__ import annotations

import time
import json
from typing import Any, Mapping

from fastapi import FastAPI, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .audit import AuditEventReporter

__all__ = ["AuditHTTPMiddleware", "install_audit_http_middleware"]


def _derive_stage(path: str) -> str:
    token = path.lower()
    if token.startswith("/orders"):
        return "order_pipeline"
    if token.startswith("/risk"):
        return "risk_pipeline"
    if token.startswith("/market"):
        return "market_data_pipeline"
    if token.startswith("/strateg"):
        return "strategy_pipeline"
    if token.startswith("/news"):
        return "news"
    if token.startswith("/broker") or token.startswith("/gateway"):
        return "broker_connectivity"
    if token.startswith("/account") or token.startswith("/positions"):
        return "performance"
    return "infra"


def _derive_caller(request: Request) -> dict[str, Any]:
    headers = request.headers
    caller = (
        getattr(request.state, "audit_caller_service", None)
        or headers.get("x-caller-service")
        or headers.get("x-service-name")
        or headers.get("x-forwarded-host")
    )
    user_agent = headers.get("user-agent")
    forwarded_for = headers.get("x-forwarded-for")
    real_ip = headers.get("x-real-ip")
    client_host = request.client.host if request.client is not None else None
    return {
        "caller_service": caller,
        "user_agent": user_agent,
        "forwarded_for": forwarded_for,
        "real_ip": real_ip,
        "client_ip": client_host,
    }


def _extract_error_detail(response: Any) -> str | None:
    payload = getattr(response, "body", None)
    if not payload:
        return None
    if isinstance(payload, (bytes, bytearray)):
        text = payload.decode("utf-8", errors="ignore").strip()
    elif isinstance(payload, str):
        text = payload.strip()
    else:
        return None
    if not text:
        return None
    if text.startswith("{") and text.endswith("}"):
        try:
            decoded = json.loads(text)
        except Exception:
            return text[:2000]
        if isinstance(decoded, Mapping):
            detail = decoded.get("detail")
            if isinstance(detail, str) and detail.strip():
                return _sanitize_error_text(detail.strip())
        return text[:2000]
    return _sanitize_error_text(text[:2000])


def _classify_failure(stage: str, status_code: int, detail: str | None) -> str | None:
    if status_code < 400:
        return None
    if status_code == 499:
        return "client_disconnected"
    detail_text = (detail or "").strip().lower()
    if status_code == 503:
        if 'broker_options_transport_unavailable' in detail_text:
            return 'broker_options_transport_unavailable'
        if 'auth_unavailable' in detail_text:
            return 'auth_store_unavailable'
        if 'contract qualification' in detail_text and ('timed out' in detail_text or 'unavailable' in detail_text):
            return 'broker_qualification_unavailable'
    if stage == "risk_pipeline" and status_code == 503:
        if "not configured" in detail_text or "unavailable" in detail_text:
            return "dependency_not_ready_or_unavailable"
        if "timeout" in detail_text:
            return "dependency_timeout"
        if "not ready" in detail_text:
            return "service_not_ready"
        return "risk_service_503"
    if stage == "market_data_pipeline" and status_code == 503:
        if "subscription_reensure_failed" in detail_text:
            return "subscription_reensure_failed"
        if "timeout" in detail_text:
            return "upstream_timeout"
        if "not ready" in detail_text or "unavailable" in detail_text:
            return "upstream_unavailable"
    if stage == "performance" and status_code == 503:
        if "timeout" in detail_text:
            return "dependency_timeout"
        if "not ready" in detail_text:
            return "service_not_ready"
        if "unavailable" in detail_text:
            return "dependency_not_ready_or_unavailable"
    if status_code == 503:
        if stage == "infra" and "simulation service is not ready" in detail_text:
            return "service_not_ready"
    if status_code >= 500:
        return "server_error"
    if status_code >= 400:
        return "client_error"
    return None


def _sanitize_error_text(text: str) -> str:
    value = text.strip()
    if not value:
        return value
    lowered = value.lower()
    traceback_index = lowered.find("traceback")
    if traceback_index >= 0:
        prefix = value[:traceback_index].strip()
        if prefix:
            value = prefix
        else:
            lines = [line.strip() for line in value.splitlines() if line.strip()]
            value = lines[0] if lines else value
    return value[:500]


def install_audit_http_middleware(
    app: FastAPI,
    *,
    service: str,
    reporter: AuditEventReporter | None,
) -> None:
    if reporter is None or not reporter.enabled:
        return

    app.add_middleware(AuditHTTPMiddleware, service=service, reporter=reporter)


class AuditHTTPMiddleware:
    """Emit audit events without Starlette BaseHTTPMiddleware call_next wrapping."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        service: str,
        reporter: AuditEventReporter,
    ) -> None:
        self.app = app
        self.service = service
        self.reporter = reporter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        start = time.perf_counter()
        stage = _derive_stage(request.url.path)
        method = request.method.upper()
        route = request.url.path
        query_params = {key: value for key, value in request.query_params.multi_items()}
        if '/mcp/oauth' in route or '/auth/oauth' in route:
            # OAuth requests can carry a code, state, PKCE binding or a callback
            # query. Record route/status only, never protocol credentials.
            query_params = {}
        status_code = 0
        body_chunks: list[bytes] = []
        body_bytes_captured = 0

        async def audit_send(message: Message) -> None:
            nonlocal body_bytes_captured, status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status") or 0)
            elif message["type"] == "http.response.body" and status_code >= 400:
                body = message.get("body", b"")
                if isinstance(body, bytes) and body_bytes_captured < 2000:
                    chunk = body[: 2000 - body_bytes_captured]
                    body_chunks.append(chunk)
                    body_bytes_captured += len(chunk)
            await send(message)

        try:
            await self.app(scope, receive, audit_send)
        except Exception as exc:
            latency_ms = (time.perf_counter() - start) * 1000.0
            request_id, correlation_id = self._request_ids(request)
            self.reporter.emit_nowait(
                event_name="http.request.failed",
                stage=stage,
                level="error",
                correlation_id=correlation_id,
                params={
                    "method": method,
                    "route": route,
                    "status_code": 500,
                    "latency_ms": round(latency_ms, 3),
                    "error": str(exc),
                    "request_id": request_id,
                    "correlation_id": correlation_id,
                    "failure_category": "unhandled_exception",
                    "query": query_params,
                    **_derive_caller(request),
                    **self._request_diagnostics(request),
                },
            )
            raise

        latency_ms = (time.perf_counter() - start) * 1000.0
        request_id, correlation_id = self._request_ids(request)
        level = "error" if status_code >= 500 else "warn" if status_code >= 400 else "info"
        detail = _extract_error_detail_from_body(body_chunks) if status_code >= 400 else None
        failure_category = _classify_failure(stage, status_code, detail)
        self.reporter.emit_nowait(
            event_name="http.request.failed" if status_code >= 400 else "http.request.completed",
            stage=stage,
            level=level,
            correlation_id=correlation_id,
            params={
                "method": method,
                "route": route,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 3),
                "request_id": request_id,
                "correlation_id": correlation_id,
                "query": query_params,
                "error_detail": detail,
                "failure_category": failure_category,
                **_derive_caller(request),
                **self._request_diagnostics(request),
            },
        )

    @staticmethod
    def _request_diagnostics(request: Request) -> dict[str, Any]:
        fields = {}
        if (code := getattr(request.state, "audit_error_code", None)) is not None:
            fields["error_code"] = code
        if (refresh := getattr(request.state, "audit_snapshot_refresh", None)) is not None:
            fields["snapshot_refresh"] = refresh
        return fields

    @staticmethod
    def _request_ids(request: Request) -> tuple[str | None, str | None]:
        state_request_id = getattr(request.state, "request_id", None)
        request_id = str(state_request_id).strip() if state_request_id else None
        correlation_id = (
            request.headers.get("x-request-id")
            or request.headers.get("x-correlation-id")
            or request_id
        )
        return request_id, correlation_id


def _extract_error_detail_from_body(body_chunks: list[bytes]) -> str | None:
    if not body_chunks:
        return None
    body = b"".join(body_chunks)
    if not body:
        return None
    return _extract_error_detail(type("_AuditBodyResponse", (), {"body": body})())
