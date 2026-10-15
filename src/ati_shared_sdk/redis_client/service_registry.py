"""Utilities for registering service instances in Redis."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from .manager import RedisClientManager

try:  # pragma: no cover - optional dependency
    from redis import exceptions as redis_exceptions
except Exception:  # pragma: no cover - executed when redis isn't installed
    redis_exceptions = None  # type: ignore[assignment]

LOGGER = logging.getLogger(__name__)

_CANONICAL_SERVICE_NAME_MAP = {
    "account": "account",
    "account-service": "account",
    "agents": "agents",
    "agents-service": "agents",
    "ai-model-ops": "ai-model-ops",
    "ai-model-ops-service": "ai-model-ops",
    "audit": "audit",
    "audit-service": "audit",
    "market-data": "market-data",
    "market-data-service": "market-data",
    "news-service": "news-service",
    "orders": "orders",
    "orders-service": "orders",
    "risk": "risk",
    "risk-service": "risk",
    "simulation": "simulation",
    "simulation-service": "simulation",
    "sim-service": "simulation",
    "strategy": "strategy",
    "strategy-service": "strategy",
}

__all__ = [
    "ServiceRegistrationConfig",
    "ServiceRegistrationError",
    "ServiceRegistrar",
]


class ServiceRegistrationError(RuntimeError):
    """Raised when registering or unregistering a service fails."""


@dataclass(slots=True)
class ServiceRegistrationConfig:
    """Configuration describing how a service should appear in Redis."""

    name: str
    """Logical service name used as the hash field."""

    registry_key: str = "services:registry"
    """Redis hash key storing service registrations."""

    url: str | None = None
    """Explicit service URL; if omitted ``scheme://host:port`` is used."""

    scheme: str = "http"
    """Scheme used when constructing the URL."""

    host: str = "127.0.0.1"
    """Hostname or IP address advertised for the service."""

    remote_ip: str | None = None
    """Optional external IP address advertised for cross-host communication."""

    port: int | None = None
    """Port exposed by the service; optional when an explicit ``url`` is provided."""

    status: str = "online"
    """Human readable service status stored alongside the registration."""

    metadata: Mapping[str, Any] = field(default_factory=dict)
    """Additional metadata bundled with the registration payload."""

    heartbeat_interval: float = 30.0
    """Interval in seconds between heartbeat updates. ``0`` disables heartbeats."""

    def __post_init__(self) -> None:
        normalized_name = _normalize_service_registry_name(self.name)
        if not normalized_name:
            raise ValueError("Service registration name cannot be empty")
        self.name = normalized_name

    def resolved_url(self) -> str:
        """Return the URL advertised for the service."""

        remote_url = _build_remote_url(self.remote_ip, scheme=self.scheme, port=self.port)
        if remote_url:
            return remote_url
        if self.url:
            return self.url.rstrip("/")

        host = (self.host or "127.0.0.1").strip()
        scheme = (self.scheme or "http").strip() or "http"

        if self.port:
            return f"{scheme}://{host}:{int(self.port)}"
        return f"{scheme}://{host}"

    def payload(self) -> dict[str, Any]:
        """Build the JSON serialisable payload stored in Redis."""

        now = datetime.now(timezone.utc).isoformat()
        metadata: dict[str, Any] = dict(self.metadata) if self.metadata else {}
        url_value: str | None = None
        config_section = metadata.get("config")
        if isinstance(config_section, Mapping):
            rest_section = config_section.get("rest")
            if isinstance(rest_section, Mapping):
                base_url = rest_section.get("base_url")
                if isinstance(base_url, str):
                    text = base_url.strip().rstrip("/")
                    if text:
                        url_value = text
        if not url_value:
            rest_section = metadata.get("rest")
            if isinstance(rest_section, Mapping):
                base_url = rest_section.get("base_url")
                if isinstance(base_url, str):
                    text = base_url.strip().rstrip("/")
                    if text:
                        url_value = text
        payload = {
            "url": url_value or self.resolved_url(),
            "status": self.status,
            "updated_at": now,
            "metadata": metadata,
        }
        if self.remote_ip:
            payload["remote_ip"] = self.remote_ip
        return payload


def _normalize_service_registry_name(name: str) -> str:
    text = str(name or "").strip().lower()
    if not text:
        return ""
    canonical_candidate = text.replace("_", "-")
    return _CANONICAL_SERVICE_NAME_MAP.get(canonical_candidate, canonical_candidate)


def _build_remote_url(
    remote_ip: str | None,
    *,
    scheme: str | None,
    port: int | None,
) -> str | None:
    if not remote_ip:
        return None
    text = remote_ip.strip()
    if not text:
        return None
    if "://" in text:
        return text.rstrip("/")
    scheme_value = (scheme or "http").strip() or "http"
    host = text
    port_value: int | None = port
    if ":" in text:
        host_part, port_part = text.rsplit(":", 1)
        if host_part.strip() and port_part.strip().isdigit():
            host = host_part.strip()
            port_value = int(port_part.strip())
    if port_value is None:
        return f"{scheme_value}://{host}"
    return f"{scheme_value}://{host}:{int(port_value)}"


class ServiceRegistrar:
    """Persist service registration details to Redis and keep them fresh."""

    def __init__(
        self,
        manager: RedisClientManager,
        config: ServiceRegistrationConfig,
        *,
        retry_attempts: int | None = None,
        retry_initial_delay: float = 0.5,
        retry_max_delay: float = 30.0,
        retry_multiplier: float = 2.0,
        retry_jitter: float = 0.25,
    ) -> None:
        self._manager = manager
        self._config = config
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._retry_attempts = (
            retry_attempts if retry_attempts is not None and retry_attempts > 0 else None
        )
        self._retry_initial_delay = max(0.0, float(retry_initial_delay))
        self._retry_max_delay = float(retry_max_delay)
        if self._retry_max_delay <= 0:
            self._retry_max_delay = self._retry_initial_delay or 0.0
        if self._retry_max_delay > 0 and self._retry_initial_delay > self._retry_max_delay:
            self._retry_max_delay = self._retry_initial_delay
        self._retry_multiplier = retry_multiplier if retry_multiplier > 0 else 1.0
        self._retry_jitter = max(0.0, float(retry_jitter))
        self._published_identity = None

    async def start(self) -> None:
        """Register the service and start the heartbeat loop."""

        self._stop_event.clear()

        try:
            await self._register_with_retry()
        except ServiceRegistrationError:
            LOGGER.error(
                "Initial service registration failed; will retry in background heartbeat loop"
            )

        if self._stop_event.is_set():
            return

        interval = max(0.0, float(self._config.heartbeat_interval))
        if interval <= 0:
            return

        async with self._lock:
            if self._task is not None and not self._task.done():
                return

            if self._stop_event.is_set():
                return

            self._task = asyncio.create_task(self._heartbeat_loop(interval))

    async def stop(self) -> None:
        """Stop heartbeats and remove the registration from Redis."""

        self._stop_event.set()

        task: asyncio.Task[None] | None = None
        async with self._lock:
            if self._task is not None:
                task = self._task
                self._task = None

        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                LOGGER.debug(
                    "Service registration heartbeat task cancelled during stop for '%s'",
                    self._config.name,
                )
            finally:
                task = None

        await self._remove_registration()

    async def _register_with_retry(self) -> None:
        attempt = 0
        delay = self._effective_initial_delay()

        while True:
            if self._stop_event.is_set():
                return

            attempt += 1
            try:
                await self._write_registration()
            except ServiceRegistrationError as exc:
                if not self._should_retry(attempt):
                    self._log_registration_give_up(exc, attempt)
                    raise

                wait_time = self._apply_jitter(delay)
                self._log_registration_failure(exc, attempt, wait_time)

                await self._sleep_with_stop(wait_time)
                delay = self._next_delay(delay)
                continue

            if attempt > 1:
                LOGGER.info(
                    "Service '%s' registration succeeded after %d attempts",
                    self._config.name,
                    attempt,
                )
            return

    async def _sleep_with_stop(self, timeout: float) -> None:
        if timeout <= 0:
            return

        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    def _effective_initial_delay(self) -> float:
        if self._retry_initial_delay > 0:
            return self._retry_initial_delay
        return 0.5

    def _next_delay(self, previous: float) -> float:
        base = previous if previous > 0 else self._effective_initial_delay()
        candidate = base * self._retry_multiplier
        if candidate <= 0:
            candidate = self._effective_initial_delay()
        return min(candidate, self._retry_max_delay if self._retry_max_delay > 0 else candidate)

    def _apply_jitter(self, value: float) -> float:
        if value <= 0 or self._retry_jitter <= 0:
            return max(0.0, value)
        jitter = value * self._retry_jitter
        if jitter <= 0:
            return max(0.0, value)
        adjusted = value + random.uniform(-jitter, jitter)
        return max(0.0, adjusted)

    def _should_retry(self, attempt: int) -> bool:
        if self._stop_event.is_set():
            return False
        if self._retry_attempts is None:
            return True
        return attempt < self._retry_attempts

    def _log_registration_failure(
        self,
        exc: ServiceRegistrationError,
        attempt: int,
        wait_time: float,
    ) -> None:
        cause = exc.__cause__ or exc
        LOGGER.warning(
            "Failed to register service '%s' (attempt %d): %s; retrying in %.2fs",
            self._config.name,
            attempt,
            cause,
            wait_time,
        )

    def _log_registration_give_up(
        self, exc: ServiceRegistrationError, attempt: int
    ) -> None:
        cause = exc.__cause__ or exc
        LOGGER.error(
            "Failed to register service '%s' after %d attempts: %s",
            self._config.name,
            attempt,
            cause,
        )

    async def _heartbeat_loop(self, interval: float) -> None:
        max_retry_delay = self._retry_max_delay if self._retry_max_delay > 0 else interval
        if max_retry_delay <= 0:
            max_retry_delay = self._effective_initial_delay()
        retry_delay = self._effective_initial_delay()
        if retry_delay <= 0:
            retry_delay = min(interval if interval > 0 else 0.5, max_retry_delay)
        next_wait = interval
        failure_count = 0
        try:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=next_wait)
                except asyncio.TimeoutError:
                    try:
                        await self._write_registration()
                    except ServiceRegistrationError as exc:
                        failure_count += 1
                        wait_time = self._apply_jitter(retry_delay)
                        cause = exc.__cause__ or exc
                        LOGGER.warning(
                            "Failed to refresh service registration for '%s' (attempt %d): %s; "
                            "retrying in %.2fs",
                            self._config.name,
                            failure_count,
                            cause,
                            wait_time,
                        )
                        next_wait = max(0.1, wait_time)
                        retry_delay = min(self._next_delay(retry_delay), max_retry_delay)
                        continue
                    if failure_count > 0:
                        LOGGER.info(
                            "Service '%s' registration refresh recovered after %d failed attempt(s)",
                            self._config.name,
                            failure_count,
                        )
                    failure_count = 0
                    retry_delay = self._effective_initial_delay()
                    if retry_delay <= 0:
                        retry_delay = min(interval if interval > 0 else 0.5, max_retry_delay)
                    next_wait = interval
        finally:
            self._stop_event.clear()

    async def _write_registration(self) -> None:
        client = await self._manager.get_client()
        payload = self._config.payload()
        identity = json.dumps({key: value for key, value in payload.items() if key != 'updated_at'},
                              sort_keys=True, separators=(',', ':'))
        try:
            # Publish topology changes atomically with their registry effect.
            # Lease heartbeats only update updated_at and must not wake clients
            # or cause downstream account/market HTTP reads every interval.
            async with client.pipeline(transaction=True) as transaction:
                transaction.hset(self._config.registry_key, self._config.name,
                                 json.dumps(payload, separators=(',', ':')))
                if identity != self._published_identity:
                    transaction.xadd(self._config.registry_key + ':changes',
                        {'topic': 'service.registry', 'subject': self._config.name},
                        maxlen=10000, approximate=True)
                await transaction.execute()
            self._published_identity = identity
        except Exception as exc:  # pragma: no cover - redis runtime errors
            await self._handle_redis_exception(exc)
            raise ServiceRegistrationError("Failed to register service in Redis") from exc

    async def _remove_registration(self) -> None:
        client = await self._manager.get_client()
        try:
            async with client.pipeline(transaction=True) as transaction:
                transaction.hdel(self._config.registry_key, self._config.name)
                transaction.xadd(self._config.registry_key + ':changes',
                    {'topic': 'service.registry', 'subject': self._config.name},
                    maxlen=10000, approximate=True)
                await transaction.execute()
            self._published_identity = None
        except Exception as exc:  # pragma: no cover - redis runtime errors
            raise ServiceRegistrationError("Failed to unregister service from Redis") from exc

    async def _handle_redis_exception(self, exc: Exception) -> None:
        should_retry = False
        if redis_exceptions is not None and isinstance(
            exc, (redis_exceptions.ConnectionError, redis_exceptions.TimeoutError)
        ):
            should_retry = True
        elif isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError)):
            should_retry = True
        elif isinstance(exc, RuntimeError):
            message = str(exc)
            if "Connection closed by server" in message or "handler is closed" in message:
                should_retry = True
        if not should_retry:
            return
        try:
            await self._manager.ensure_connected()
        except Exception:  # pragma: no cover - defensive reconnection guard
            LOGGER.debug(
                "Failed to re-establish Redis connection after registration error",
                exc_info=True,
            )
