"""Helpers for resolving service configuration metadata from discovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Mapping, Sequence

from ati_shared_sdk.common.discovery import (
    ServiceDiscovery,
    ServiceEndpointResolver,
    ServiceInstance,
    normalize_service_url,
)

__all__ = [
    "ResolvedRedisConfig",
    "ResolvedServiceConfig",
    "ServiceConfigResolver",
]


@dataclass(slots=True, frozen=True)
class ResolvedRedisConfig:
    """Redis channel metadata resolved for a service."""

    channel_prefix: str | None = None
    channels: Mapping[str, str] = field(default_factory=dict)
    channel_patterns: Mapping[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class ResolvedServiceConfig:
    """Structured configuration details resolved for a service."""

    base_url: str | None = None
    redis: ResolvedRedisConfig = field(default_factory=ResolvedRedisConfig)
    instance: ServiceInstance | None = None

    def channel(self, key: str, default: str | None = None) -> str | None:
        """Return a Redis channel from the resolved mapping."""

        return self.redis.channels.get(key, default)


class ServiceConfigResolver:
    """Resolve REST and Redis configuration for dependent services."""

    def __init__(
        self,
        name: str | None,
        *,
        discovery: ServiceDiscovery | None = None,
        metadata_keys: Sequence[str] | None = None,
        explicit_base_url: str | None = None,
        explicit_channel_prefix: str | None = None,
        explicit_channels: Mapping[str, str] | None = None,
        refresh_interval: float = 5.0,
        resolver: Callable[[str], Awaitable[ServiceInstance | None]] | None = None,
    ) -> None:
        self._name = name
        self._discovery = discovery
        self._metadata_keys = tuple(metadata_keys or ())
        self._resolver_override = resolver
        self._explicit_base_url = normalize_service_url(explicit_base_url)
        self._explicit_channel_prefix = _normalize_prefix(explicit_channel_prefix)
        self._explicit_channels = _filter_channels(explicit_channels)
        self._last_instance: ServiceInstance | None = None
        self._last_config = ResolvedServiceConfig(
            base_url=self._explicit_base_url,
            redis=ResolvedRedisConfig(
                channel_prefix=self._explicit_channel_prefix,
                channels=dict(self._explicit_channels),
                channel_patterns={},
            ),
            instance=None,
        )

        resolver_callback: Callable[[str], Awaitable[ServiceInstance | None]] | None = None
        if name is not None and (resolver is not None or discovery is not None):
            resolver_callback = self._resolve_service_instance

        self._endpoint = (
            ServiceEndpointResolver(
                discovery if resolver is None else None,
                name,
                default_url=self._explicit_base_url,
                metadata_keys=self._metadata_keys,
                refresh_interval=refresh_interval,
                resolver=resolver_callback,
            )
            if name is not None
            else None
        )

    @property
    def endpoint(self) -> ServiceEndpointResolver | None:
        """Expose the wrapped endpoint resolver, if any."""

        return self._endpoint

    @property
    def last_instance(self) -> ServiceInstance | None:
        """Return the most recently resolved service instance."""

        return self._last_instance

    @property
    def current(self) -> ResolvedServiceConfig:
        """Return the most recently resolved service configuration."""

        return self._last_config

    def update_explicit(
        self,
        *,
        base_url: str | None = None,
        channel_prefix: str | None = None,
        channels: Mapping[str, str] | None = None,
    ) -> None:
        """Update fallback configuration used when discovery has no metadata."""

        if base_url is not None:
            self._explicit_base_url = normalize_service_url(base_url)
            if self._endpoint is not None:
                self._endpoint.set_default(self._explicit_base_url)
        if channel_prefix is not None:
            self._explicit_channel_prefix = _normalize_prefix(channel_prefix)
        if channels is not None:
            self._explicit_channels = _filter_channels(channels)
        self._last_config = self._build_config(
            self._endpoint.current() if self._endpoint is not None else self._explicit_base_url
        )

    async def resolve(self, *, force: bool = False) -> ResolvedServiceConfig:
        """Resolve the latest configuration, optionally bypassing the cache."""

        url: str | None
        if self._endpoint is not None:
            if force:
                url = await self._endpoint.refresh(force=True)
            else:
                url = await self._endpoint.resolve()
        else:
            url = self._explicit_base_url
        config = self._build_config(url)
        self._last_config = config
        return config

    async def _resolve_service_instance(self, name: str) -> ServiceInstance | None:
        instance: ServiceInstance | None
        if self._resolver_override is not None:
            instance = await self._resolver_override(name)
        elif self._discovery is not None:
            instance = await self._discovery.get_service(name)
        else:
            instance = None
        self._last_instance = instance
        return instance

    def _build_config(self, url: str | None) -> ResolvedServiceConfig:
        (
            metadata_url,
            metadata_prefix,
            metadata_channels,
            metadata_channel_patterns,
        ) = _extract_config(self._last_instance)
        resolved_url = normalize_service_url(url)
        base_url = resolved_url or metadata_url or self._explicit_base_url
        channel_prefix = (
            metadata_prefix if metadata_prefix is not None else self._explicit_channel_prefix
        )
        channels: dict[str, str] = dict(self._explicit_channels)
        channels.update(metadata_channels)
        return ResolvedServiceConfig(
            base_url=base_url,
            redis=ResolvedRedisConfig(
                channel_prefix=channel_prefix,
                channels=channels,
                channel_patterns=metadata_channel_patterns,
            ),
            instance=self._last_instance,
        )


def _normalize_prefix(value: str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or ""
    return str(value).strip()


def _normalize_optional_str(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _filter_channels(channels: Mapping[str, object] | None) -> dict[str, str]:
    if not channels:
        return {}
    filtered: dict[str, str] = {}
    for key, raw_value in channels.items():
        if not key:
            continue
        value = _normalize_optional_str(raw_value)
        if value is None:
            continue
        filtered[str(key)] = value
    return filtered


def _extract_config(
    instance: ServiceInstance | None,
) -> tuple[str | None, str | None, dict[str, str], dict[str, str]]:
    if instance is None:
        return None, None, {}, {}
    metadata = instance.metadata or {}
    if not isinstance(metadata, Mapping):
        return None, None, {}, {}
    config = metadata.get("config")
    if not isinstance(config, Mapping):
        return None, None, {}, {}

    base_url = None
    redis_prefix = None
    redis_channels: dict[str, str] = {}
    redis_channel_patterns: dict[str, str] = {}

    rest_config = config.get("rest")
    if isinstance(rest_config, Mapping):
        base_url = normalize_service_url(_normalize_optional_str(rest_config.get("base_url")))

    redis_config = config.get("redis")
    if isinstance(redis_config, Mapping):
        redis_prefix = _normalize_optional_str(redis_config.get("channel_prefix"))
        redis_channels = _filter_channels(redis_config.get("channels"))
        redis_channel_patterns = _filter_channels(redis_config.get("channel_patterns"))

    return base_url, redis_prefix, redis_channels, redis_channel_patterns
