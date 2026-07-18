"""Shared utilities reused across backend services.

Keep this package initializer deliberately lightweight.  Several low-level
modules (including :mod:`ati_shared_sdk.common.discovery`) are imported by shared
configuration code; eagerly importing ``service_clients`` here makes that
path loop back into ``ati_shared_sdk.shared.service_config`` while it is still being
initialised.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "DEFAULT_PRICE_NORMALIZATION_RULES",
    "DiscoveredServiceClientBootstrap",
    "DiscoveredServiceClientSpec",
    "stop_discovered_service_clients",
]


def __getattr__(name: str) -> Any:
    """Lazily preserve the package-level convenience exports."""

    if name == "DEFAULT_PRICE_NORMALIZATION_RULES":
        value = import_module(".pricing_defaults", __name__).DEFAULT_PRICE_NORMALIZATION_RULES
    elif name in {
        "DiscoveredServiceClientBootstrap",
        "DiscoveredServiceClientSpec",
        "stop_discovered_service_clients",
    }:
        value = getattr(import_module(".service_clients", __name__), name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
