"""Shared audit event reporter for service-to-watchdog collection."""

from __future__ import annotations

import asyncio
from collections import deque
import logging
from time import monotonic
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from .discovery import ServiceDiscovery, ServiceEndpointResolver, ServiceInstance
from .audit_discovery import resolve_audit_endpoint

import httpx

__all__ = ["AuditEventReporter", "build_audit_reporter_from_env"]

LOGGER = logging.getLogger(__name__)
_COLLECTOR_BACKLOG_TTL_SECONDS = 300


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_truthy(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    token = value.strip().lower()
    if not token:
        return default
    return token in {"1", "true", "yes", "on"}


class AuditEventReporter:
    """Asynchronous fire-and-forget reporter for audit events."""

    def __init__(
        self,
        collector_url: str,
        *,
        service: str,
        enabled: bool = True,
        timeout_seconds: float = 1.0,
        auth_token: str | None = None,
        max_pending_tasks: int = 1000,
        discovery_provider: Callable[[], ServiceDiscovery | None] | None = None,
        ingest_url: str | None = None,
    ) -> None:
        base = (collector_url or "").strip().rstrip("/")
        self._endpoint = (ingest_url or "").strip() or (f"{base}/watchdog/collect/events" if base else "")
        self._service = service.strip()
        self._enabled = bool(enabled and (self._endpoint or discovery_provider) and self._service)
        self._discovery_provider = discovery_provider
        self._resolver = ServiceEndpointResolver(None, "audit-collector", resolver=self._discover_endpoint, retain_last_known=False)
        self._last_failure_log = float("-inf")
        self._timeout_seconds = max(0.1, float(timeout_seconds))
        self._auth_token = auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else None
        self._max_pending_tasks = max(10, int(max_pending_tasks))

        self._client: httpx.AsyncClient | None = None
        self._pending: set[asyncio.Task[None]] = set()
        self._deferred: deque[tuple[float, dict[str, Any]]] = deque()
        self._drain_task: asyncio.Task[None] | None = None
        self._collector_mode = not bool((ingest_url or "").strip())
        self._dropped_count = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    async def start(self) -> None:
        if not self._enabled or self._client is not None:
            return
        self._client = httpx.AsyncClient(timeout=self._timeout_seconds)

    async def aclose(self) -> None:
        pending = list(self._pending)
        if self._drain_task is not None:
            pending.append(self._drain_task)
            self._drain_task = None
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._pending.clear()
        if self._deferred:
            self._dropped_count += len(self._deferred)
            LOGGER.warning("Audit collector closed with unsent events | service=%s count=%s",
                           self._service, len(self._deferred))
            self._deferred.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def emit_nowait(
        self,
        *,
        event_id: str | None = None,
        event_name: str,
        stage: str,
        level: str = "info",
        correlation_id: str | None = None,
        upstream_event_id: str | None = None,
        strategy_id: str | None = None,
        symbols: Sequence[str] | None = None,
        client_id: str | None = None,
        session_id: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> str | None:
        if not self._enabled:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        if len(self._pending) + len(self._deferred) >= self._max_pending_tasks:
            self._dropped_count += 1
            return None

        resolved_event_id = str(event_id).strip() if event_id is not None else ""
        if not resolved_event_id:
            resolved_event_id = str(uuid.uuid4())

        payload = {
            "event_id": resolved_event_id,
            "event_name": event_name,
            "event_time": _utc_now_iso(),
            "service": self._service,
            "stage": stage,
            "level": level,
            "correlation_id": correlation_id,
            "upstream_event_id": upstream_event_id,
            "strategy_id": strategy_id,
            "symbols": list(symbols or []),
            "client_id": client_id,
            "session_id": session_id,
            "params": dict(params or {}),
        }
        task = loop.create_task(self._post_event(payload))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return resolved_event_id

    async def _discover_endpoint(self, name: str) -> ServiceInstance | None:
        provider = self._discovery_provider
        discovery = provider() if provider is not None else None
        if discovery is None:
            return None
        instance = await discovery.get_service(name)
        return resolve_audit_endpoint(instance, "audit_collector", "events_path")

    def _record_failure(self, reason: str) -> None:
        self._dropped_count += 1
        now = monotonic()
        if now - self._last_failure_log >= 30.0:
            self._last_failure_log = now
            LOGGER.warning(
                "Audit event delivery unavailable | service=%s reason=%s dropped=%s",
                self._service, reason, self._dropped_count,
            )

    async def _post_event(self, payload: Mapping[str, Any]) -> None:
        if not self._enabled:
            return
        # Only defer a known unsubmitted collector event. A timeout after
        # writing or an HTTP response can mean acceptance; do not replay it.
        reason = "backlog" if self._deferred else await self._send_once(payload)
        if reason is None:
            return
        if not (self._collector_mode and payload.get("event_id") and payload.get("event_time")):
            self._record_failure(reason)
            return
        if len(self._deferred) >= self._max_pending_tasks:
            self._record_failure("collector_backlog_full")
            return
        self._deferred.append((monotonic() + _COLLECTOR_BACKLOG_TTL_SECONDS, dict(payload)))
        if self._drain_task is None or self._drain_task.done():
            LOGGER.warning("Audit collector delivery deferred | service=%s reason=%s", self._service, reason)
            self._drain_task = asyncio.create_task(self._drain_collector())

    async def _drain_collector(self) -> None:
        delay = 1
        while self._deferred:
            await asyncio.sleep(delay)
            while self._deferred:
                expires, payload = self._deferred[0]
                if monotonic() >= expires:
                    self._deferred.popleft()
                    self._record_failure("collector_backlog_expired")
                    continue
                if await self._send_once(payload) is not None:
                    delay = min(delay * 2, 10)
                    break
                self._deferred.popleft()
                delay = 1

    async def _send_once(self, payload: Mapping[str, Any]) -> str | None:
        """Return a retry reason only when no event bytes could have been sent."""
        if self._client is None:
            await self.start()
        client = self._client
        if client is None:
            return
        headers: dict[str, str] = {}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        try:
            endpoint = self._endpoint
            if not endpoint:
                try:
                    endpoint = await asyncio.wait_for(self._resolver.resolve(), self._timeout_seconds)
                except TimeoutError:
                    return "discovery_timeout"
            if not endpoint:
                return "collector_not_registered"
            response = await client.post(endpoint, json={"events": [dict(payload)]}, headers=headers)
            response.raise_for_status()
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return "collector_connect_failed"
        except Exception:
            self._record_failure("discovery_or_transport_error")
        return None


def build_audit_reporter_from_env(
    env: Mapping[str, str],
    *,
    service: str,
    discovery_provider: Callable[[], ServiceDiscovery | None] | None = None,
) -> AuditEventReporter | None:
    collector_url = (
        env.get("AUDIT_COLLECTOR_URL")
        or env.get("SERVICE_WATCHDOG_COLLECTOR_URL")
        or ""
    ).strip()
    ingest_url = (env.get("AUDIT_INGEST_URL") or "").strip()
    if not ingest_url and not collector_url and discovery_provider is None:
        return None

    enabled = _is_truthy(env.get("AUDIT_COLLECTOR_ENABLED"), default=True)
    timeout_seconds = env.get("AUDIT_COLLECTOR_TIMEOUT_SECONDS")
    try:
        timeout = float(timeout_seconds) if timeout_seconds else 1.0
    except ValueError:
        timeout = 1.0

    max_pending_raw = env.get("AUDIT_COLLECTOR_MAX_PENDING")
    try:
        max_pending = int(max_pending_raw) if max_pending_raw else 1000
    except ValueError:
        max_pending = 1000

    token = env.get("AUDIT_COLLECTOR_TOKEN")

    return AuditEventReporter(
        collector_url,
        service=service,
        ingest_url=ingest_url,
        enabled=enabled,
        timeout_seconds=timeout,
        auth_token=token,
        max_pending_tasks=max_pending,
        discovery_provider=discovery_provider,
    )

