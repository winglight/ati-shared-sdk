"""Lightweight interfaces for the unified market data layer."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence

__all__ = [
    "BusSubscriptionToken",
    "DataLayerMode",
    "DataSourceError",
    "DataSourceManagerProtocol",
    "RedisDataLayerManager",
    "DataSubscriptionRequest",
    "DataSubscriptionToken",
    "EventBusProtocol",
    "EventEnvelope",
    "get_data_layer_mode",
    "get_data_source_manager",
    "is_dual_mode",
    "is_legacy_mode",
    "is_unified_mode",
    "reset_data_source_manager",
    "set_data_source_manager",
]


DataLayerMode = str

DATA_LAYER_MODE_ENV = "DATA_LAYER_MODE"
DEFAULT_DATA_LAYER_MODE: DataLayerMode = "unified"


class DataSourceError(RuntimeError):
    """Raised when the unified data layer encounters an error."""


@dataclass(frozen=True)
class EventEnvelope:
    """Envelope for events published on the data layer event bus."""

    topic: str
    symbol: str | None = None
    payload: Mapping[str, Any] | None = None
    ts_ns: int | None = None


@dataclass(frozen=True)
class BusSubscriptionToken:
    """Token returned when subscribing to the event bus."""

    topic: str
    identifier: str


@dataclass(frozen=True)
class DataSubscriptionRequest:
    """Request payload for data-layer subscriptions."""

    channel: str
    symbol: str
    interval: str | None = None
    options: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class DataSubscriptionToken:
    """Token returned when a data subscription is established."""

    channel: str
    symbol: str
    identifier: str
    options: Mapping[str, Any] | None = None


class EventBusProtocol(Protocol):
    """Protocol describing the event bus exposed by the data layer."""

    def subscribe(
        self, pattern: str, callback: Callable[[EventEnvelope], Any]
    ) -> BusSubscriptionToken:
        ...

    def unsubscribe(self, token: BusSubscriptionToken) -> None:
        ...


class DataSourceManagerProtocol(Protocol):
    """Protocol describing the unified data source manager surface."""

    event_bus: EventBusProtocol

    async def history(
        self, request: DataSubscriptionRequest
    ) -> Sequence[Mapping[str, Any]]:
        ...

    async def subscribe(
        self, request: DataSubscriptionRequest
    ) -> DataSubscriptionToken:
        ...

    async def unsubscribe(self, token: DataSubscriptionToken) -> None:
        ...


_manager_lock = threading.Lock()
_manager: DataSourceManagerProtocol | None = None


def set_data_source_manager(manager: DataSourceManagerProtocol | None) -> None:
    """Register a global data source manager instance."""

    with _manager_lock:
        global _manager
        _manager = manager


def reset_data_source_manager() -> None:
    """Reset the configured data source manager."""

    set_data_source_manager(None)


def get_data_source_manager() -> DataSourceManagerProtocol:
    """Return the configured data source manager or raise if missing."""

    with _manager_lock:
        manager = _manager
    if manager is None:
        raise RuntimeError("Data source manager is not configured")
    return manager


def get_data_layer_mode() -> DataLayerMode:
    """Return the configured data layer mode, normalised to lowercase."""

    value = os.getenv(DATA_LAYER_MODE_ENV, DEFAULT_DATA_LAYER_MODE)
    return value.strip().lower() or DEFAULT_DATA_LAYER_MODE


def is_unified_mode(mode: DataLayerMode | None = None) -> bool:
    """Return ``True`` when the mode enables unified data-layer access."""

    mode = mode if mode is not None else get_data_layer_mode()
    return mode in {"unified", "dual"}


def is_dual_mode(mode: DataLayerMode | None = None) -> bool:
    """Return ``True`` when both legacy and unified modes are enabled."""

    mode = mode if mode is not None else get_data_layer_mode()
    return mode == "dual"


def is_legacy_mode(mode: DataLayerMode | None = None) -> bool:
    """Return ``True`` when the legacy data access pipeline should be used."""

    mode = mode if mode is not None else get_data_layer_mode()
    return mode == "legacy"


def __getattr__(name: str) -> Any:
    if name == "RedisDataLayerManager":
        from .redis_manager import RedisDataLayerManager

        return RedisDataLayerManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
