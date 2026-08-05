"""Canonical generic conformance fixture for conditional routing runtimes."""

from __future__ import annotations

import copy
from typing import Any


_GENERIC_ROUTING_LIFECYCLE_V1: dict[str, Any] = {
    "schemaVersion": "generic-routing-lifecycle-fixture.v1",
    "symbol": "TEST",
    "timeframe": "1m",
    "bars": [
        {
            "timestamp": "2026-01-05T14:30:00Z",
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "candidateRouteKey": "A",
        },
        {
            "timestamp": "2026-01-05T14:31:00Z",
            "open": 101.0,
            "high": 102.0,
            "low": 100.0,
            "close": 101.5,
            "candidateRouteKey": "A",
        },
        {
            "timestamp": "2026-01-05T14:32:00Z",
            "open": 102.0,
            "high": 103.0,
            "low": 101.0,
            "close": 102.5,
            "candidateRouteKey": "B",
        },
        {
            "timestamp": "2026-01-05T14:33:00Z",
            "open": 103.0,
            "high": 104.0,
            "low": 102.0,
            "close": 103.5,
            "candidateRouteKey": "B",
        },
    ],
    "expected": [
        {
            "candidateRouteKey": "A",
            "effectiveRouteKey": "A",
            "executedBranch": "A",
            "orderState": "PENDING_ORDER",
            "positionOwnerRouteKey": None,
            "exitReason": None,
        },
        {
            "candidateRouteKey": "A",
            "effectiveRouteKey": "A",
            "executedBranch": "A",
            "orderState": "FILLED",
            "positionOwnerRouteKey": "A",
            "exitReason": None,
        },
        {
            "candidateRouteKey": "B",
            "effectiveRouteKey": "A",
            "executedBranch": "A",
            "orderState": "PENDING_ORDER",
            "positionOwnerRouteKey": "A",
            "exitReason": "owner_reverse_signal",
        },
        {
            "candidateRouteKey": "B",
            "effectiveRouteKey": "B",
            "executedBranch": "B",
            "orderState": "FILLED",
            "positionOwnerRouteKey": None,
            "exitReason": "owner_reverse_signal",
        },
    ],
}


def generic_routing_lifecycle_fixture_v1() -> dict[str, Any]:
    """Return an isolated copy so tests cannot mutate the shared golden sequence."""

    return copy.deepcopy(_GENERIC_ROUTING_LIFECYCLE_V1)


__all__ = ["generic_routing_lifecycle_fixture_v1"]
