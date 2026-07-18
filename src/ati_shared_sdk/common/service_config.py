"""Helpers for building structured service metadata payloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "ServiceRestConfig",
    "ServiceRedisConfig",
    "ServiceConfigMetadata",
    "build_service_metadata",
    "resolve_service_base_url",
]


@dataclass(slots=True)
class ServiceRestConfig:
    """REST configuration advertised through service metadata."""

    base_url: str | None = None
    remote_ip: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the REST configuration to a metadata payload."""

        data: dict[str, Any] = {}
        if self.base_url:
            data["base_url"] = self.base_url
        if self.remote_ip:
            data["remote_ip"] = self.remote_ip
        return data


@dataclass(slots=True)
class ServiceRedisConfig:
    """Redis channel configuration advertised through service metadata."""

    channel_prefix: str | None = None
    channels: Mapping[str, str] = field(default_factory=dict)
    channel_patterns: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the Redis configuration to a metadata payload."""

        data: dict[str, Any] = {}
        if self.channel_prefix is not None:
            data["channel_prefix"] = self.channel_prefix
        if self.channels:
            data["channels"] = dict(self.channels)
        if self.channel_patterns:
            data["channel_patterns"] = dict(self.channel_patterns)
        return data


@dataclass(slots=True)
class ServiceConfigMetadata:
    """Structured configuration included in service registration metadata."""

    redis: ServiceRedisConfig | None = None
    rest: ServiceRestConfig | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the service configuration to a metadata payload."""

        payload: dict[str, Any] = {}
        if self.redis is not None:
            redis_data = self.redis.to_dict()
            if redis_data:
                payload["redis"] = redis_data
        if self.rest is not None:
            rest_data = self.rest.to_dict()
            if rest_data:
                payload["rest"] = rest_data
        if self.extras:
            payload.update(self.extras)
        return payload


def resolve_service_base_url(
    explicit_url: str | None,
    scheme: str | None,
    host: str | None,
    port: int | None,
    remote_ip: str | None = None,
) -> str | None:
    """Derive the advertised base URL for a service."""

    if remote_ip:
        remote_url = _build_remote_url(remote_ip, scheme=scheme, port=port)
        if remote_url:
            return remote_url
    if explicit_url:
        url = explicit_url.strip()
        if url:
            return url.rstrip("/")
    host_value = (host or "").strip()
    if not host_value:
        return None
    scheme_value = (scheme or "http").strip() or "http"
    if port is None:
        return f"{scheme_value}://{host_value}"
    return f"{scheme_value}://{host_value}:{int(port)}"


def _build_remote_url(
    remote_ip: str,
    *,
    scheme: str | None = None,
    port: int | None = None,
) -> str | None:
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


def build_service_metadata(
    *,
    version: str,
    docs_url: str | None,
    openapi_url: str | None,
    config: ServiceConfigMetadata | None = None,
    extra_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the canonical metadata payload for service registration."""

    metadata: dict[str, Any] = {"version": version}
    if docs_url:
        metadata["docs_url"] = docs_url
    if openapi_url:
        metadata["openapi_url"] = openapi_url
    if config is not None:
        config_data = config.to_dict()
        if config_data:
            metadata["config"] = config_data
    if extra_metadata:
        metadata.update(extra_metadata)
    return metadata
