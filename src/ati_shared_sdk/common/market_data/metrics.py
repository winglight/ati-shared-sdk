"""Utility classes for tracking market data subscription health."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from typing import Mapping

__all__ = ["SubscriptionHealthMetrics"]


@dataclass(slots=True)
class SubscriptionHealthMetrics:
    """Thread-safe counters describing subscription stability."""

    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _failures: int = 0
    _retries: int = 0

    def record_failure(self) -> None:
        """Increment the failure counter."""

        with self._lock:
            self._failures += 1

    def record_retry(self) -> None:
        """Increment the retry counter."""

        with self._lock:
            self._retries += 1

    def snapshot(self) -> Mapping[str, int]:
        """Return a copy of the current counters."""

        with self._lock:
            return {
                "failures": self._failures,
                "retries": self._retries,
            }
