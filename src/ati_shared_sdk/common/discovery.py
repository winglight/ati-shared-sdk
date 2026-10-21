"""Service discovery helpers for dynamically registered microservices."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
import ast
from time import monotonic
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import urljoin, urlsplit, urlunsplit

from ati_shared_sdk.redis_client.manager import RedisClientManager

__all__ = [
    "ServiceDiscovery",
    "ServiceDiscoveryError",
    "ServiceInstance",
    "RedisServiceDiscovery",
    "ServiceEndpointResolver",
    "build_service_url",
    "normalize_service_url",
]


LOGGER = logging.getLogger(__name__)


class ServiceDiscoveryError(RuntimeError):
    """Raised when a service discovery backend encounters an error."""


@dataclass(slots=True)
class ServiceInstance:
    """Representation of a discovered service instance."""

    name: str
    url: str
    status: str | None = None
    updated_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ServiceDiscovery:
    """Abstract interface for service discovery implementations."""

    async def get_service(self, name: str) -> ServiceInstance | None:
        """Return metadata for a given service name if available."""

        raise NotImplementedError


class RedisServiceDiscovery(ServiceDiscovery):
    """Service discovery backed by a Redis hash table."""

    def __init__(
        self,
        manager: RedisClientManager,
        *,
        registry_key: str = "services:registry",
    ) -> None:
        self._manager = manager
        self._registry_key = registry_key

    async def get_service(self, name: str) -> ServiceInstance | None:
        client = await self._manager.get_client()
        try:
            raw_value = await client.hget(self._registry_key, name)
        except Exception as exc:  # pragma: no cover - redis runtime errors
            raise ServiceDiscoveryError(f"Failed to query service '{name}'") from exc

        if raw_value is None:
            return None

        if isinstance(raw_value, bytes):
            raw_text = raw_value.decode("utf-8", errors="ignore").strip()
        else:
            raw_text = str(raw_value).strip()

        if not raw_text:
            return None

        payload: Mapping[str, Any]
        if raw_text.startswith("{"):
            try:
                loaded = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ServiceDiscoveryError(
                    f"Service '{name}' registration payload is invalid JSON"
                ) from exc
            if not isinstance(loaded, Mapping):
                raise ServiceDiscoveryError(
                    f"Service '{name}' registration payload must be an object"
                )
            payload = loaded
        else:
            payload = {"url": raw_text}

        url = self._extract_url(payload)
        if not url:
            return None

        status = self._coerce_str(payload.get("status"))
        updated_at = self._coerce_str(payload.get("updated_at"))
        metadata = self._extract_metadata(payload)
        return ServiceInstance(
            name=name,
            url=url,
            status=status,
            updated_at=updated_at,
            metadata=metadata,
        )

    @staticmethod
    def _coerce_str(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _extract_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        if isinstance(payload, Mapping):
            meta_value = payload.get("metadata") or payload.get("meta")
            if isinstance(meta_value, Mapping):
                metadata = dict(meta_value)
        return metadata

    @staticmethod
    def _extract_url(payload: Mapping[str, Any]) -> str | None:
        if not isinstance(payload, Mapping):
            return None

        meta = payload.get("metadata")
        if isinstance(meta, Mapping):
            config = meta.get("config")
            if isinstance(config, Mapping):
                rest_config = config.get("rest")
                if isinstance(rest_config, Mapping):
                    for key in ("base_url", "url", "endpoint", "address"):
                        bu = rest_config.get(key)
                        if isinstance(bu, str) and bu.strip():
                            return bu.strip()
            for key in ("rest_base_url", "api_base_url", "api_url", "base_url", "endpoint", "url"):
                mv = meta.get(key)
                if isinstance(mv, str) and mv.strip():
                    return mv.strip()
        candidates = ("url", "base_url", "endpoint", "address")
        for key in candidates:
            value = payload.get(key)
            if isinstance(value, str):
                trimmed = value.strip()
                if trimmed:
                    return trimmed
        host = payload.get("host")
        port = payload.get("port")
        if isinstance(host, str) and host.strip():
            scheme = RedisServiceDiscovery._coerce_str(payload.get("scheme")) or "http"
            if isinstance(port, (int, float)):
                port_str = str(int(port))
            elif isinstance(port, str) and port.strip():
                port_str = port.strip()
            else:
                port_str = ""
            if port_str:
                return f"{scheme}://{host.strip()}:{port_str}"
            return f"{scheme}://{host.strip()}"
        return None


def normalize_service_url(url: str | None, *, default_scheme: str = "http") -> str | None:
    """Return a normalized service URL or ``None`` when the input is empty."""

    if url is None:
        return None

    text = url.strip()
    if not text:
        return None

    normalized = text
    if "://" not in normalized:
        stripped = normalized.lstrip("/")
        if not stripped:
            return None
        normalized = f"{default_scheme}://{stripped}"
    try:
        parts = urlsplit(normalized)
        host = parts.hostname or ""
        if host == "0.0.0.0":
            netloc = f"127.0.0.1:{parts.port}" if parts.port else "127.0.0.1"
            normalized = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        pass
    return normalized.rstrip("/")


def build_service_url(
    instance: ServiceInstance | None,
    *,
    metadata_keys: Sequence[str] | None = None,
    default: str | None = None,
) -> str | None:
    """Derive a usable URL from discovery metadata with fallbacks."""

    if instance is not None:
        remote_ip = _extract_remote_ip(instance.metadata or {})
        if remote_ip:
            remote_url = _build_remote_url(
                remote_ip,
                fallback_url=instance.url,
            )
            if remote_url:
                normalized = normalize_service_url(remote_url)
                if normalized:
                    return normalized
    keys = metadata_keys or (
        "rest_base_url",
        "api_base_url",
        "api_url",
        "base_url",
        "endpoint",
        "url",
    )
    absolute_metadata: list[str] = []
    relative_metadata: list[str] = []
    metadata = instance.metadata if instance is not None else {}
    if isinstance(metadata, Mapping):
        for key in keys:
            value = metadata.get(key)
            if not isinstance(value, str):
                continue
            text = value.strip()
            if not text:
                continue
            if "://" in text:
                absolute_metadata.append(text)
            else:
                base = instance.url if instance is not None else default
                if base:
                    normalized_base = normalize_service_url(base)
                    if normalized_base:
                        relative_metadata.append(
                            urljoin(f"{normalized_base}/", text.lstrip("/"))
                        )
    candidates = absolute_metadata + relative_metadata
    if instance is not None and instance.url:
        candidates.append(instance.url)
    if default:
        candidates.append(default)
    for candidate in candidates:
        normalized = normalize_service_url(candidate)
        if normalized:
            return normalized
    return None


def _build_remote_url(
    remote_ip: str,
    *,
    fallback_url: str | None = None,
) -> str | None:
    raw = remote_ip.strip()
    if not raw:
        return None
    if "://" in raw:
        return raw
    if fallback_url:
        fallback = normalize_service_url(fallback_url)
    else:
        fallback = None
    if fallback:
        parts = urlsplit(fallback)
        if parts.port is not None:
            return f"{parts.scheme}://{raw}:{parts.port}"
        return f"{parts.scheme}://{raw}"
    return f"http://{raw}"


def _extract_remote_ip(metadata: Mapping[str, Any]) -> str | None:
    if not isinstance(metadata, Mapping):
        return None
    for key in ("remote_ip", "remoteIp", "external_ip", "externalIp"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    config = metadata.get("config")
    if isinstance(config, Mapping):
        rest_config = config.get("rest")
        if isinstance(rest_config, Mapping):
            value = rest_config.get("remote_ip")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


class ServiceEndpointResolver:
    """Cache-aware helper resolving service URLs via discovery."""

    def __init__(
        self,
        discovery: ServiceDiscovery | None,
        name: str,
        *,
        default_url: str | None = None,
        metadata_keys: Sequence[str] | None = None,
        refresh_interval: float = 5.0,
        resolver: Callable[[str], Awaitable[ServiceInstance | None]] | None = None,
        retain_last_known: bool = True,
    ) -> None:
        self._discovery = discovery
        self._name = name
        self._default_url = normalize_service_url(default_url)
        self._metadata_keys = metadata_keys
        self._refresh_interval = max(0.0, refresh_interval)
        self._current_url = self._default_url
        self._last_refresh = 0.0
        self._lock = asyncio.Lock()
        self._resolver = resolver
        self._retain_last_known = retain_last_known

    @property
    def name(self) -> str:
        return self._name

    def current(self) -> str | None:
        """Return the cached URL without performing discovery."""

        return self._current_url or self._default_url

    def set_default(self, url: str | None) -> None:
        """Update the fallback URL used when discovery has no entry."""

        self._default_url = normalize_service_url(url)
        if self._current_url is None:
            self._current_url = self._default_url

    async def resolve(self) -> str | None:
        """Return the latest known URL, refreshing if required."""

        return await self.refresh(force=False)

    async def refresh(self, *, force: bool = False) -> str | None:
        """Refresh the cached URL from discovery if needed."""

        if self._refresh_interval <= 0 and not force:
            return self._current_url
        now = monotonic()
        if (not force and (now - self._last_refresh) < self._refresh_interval
                and (self._current_url is not None or not self._lock.locked())):
            return self._current_url

        async with self._lock:
            now = monotonic()
            if not force and (now - self._last_refresh) < self._refresh_interval:
                return self._current_url
            if not self._retain_last_known:
                self._current_url = None
            instance = None
            if callable(self._resolver):
                try:
                    instance = await self._resolver(self._name)
                except Exception:
                    LOGGER.debug("Service endpoint resolver failed", exc_info=True)
                    instance = None
            if instance is None and self._discovery is not None:
                try:
                    instance = await self._discovery.get_service(self._name)
                except Exception:
                    LOGGER.debug("Service discovery failed for %s", self._name, exc_info=True)
                    instance = None
            resolved_url = build_service_url(
                instance,
                metadata_keys=self._metadata_keys,
                default=self._default_url,
            )
            # Publish freshness only when discovery completes. A concurrent
            # cold reader must await this lookup, not receive a cached None
            # while the first Redis request is still in flight.
            self._last_refresh = monotonic()
            # Keep the last known good endpoint when discovery briefly misses or
            # returns an incomplete payload. Status may be transient; a usable
            # URL should only change when discovery provides another usable URL.
            if self._retain_last_known and self._current_url and resolved_url is None:
                return self._current_url
            self._current_url = resolved_url
            return self._current_url


def _parse_metadata(metadata: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(metadata, Mapping):
        return {}
    raw = metadata.get("config")
    if isinstance(raw, Mapping):
        return raw
    return metadata


def _parse_str_payload(raw: str | None) -> Mapping[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        try:
            parsed = ast.literal_eval(raw)
        except Exception:
            return {}
    if isinstance(parsed, Mapping):
        return parsed
    return {}

