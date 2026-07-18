"""Shared history replay configuration helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

__all__ = [
    "DEFAULT_HISTORY_MAX_BARS_PER_REQUEST",
    "DEFAULT_HISTORY_MAX_SPAN",
    "DEFAULT_HISTORY_RETRY_ATTEMPTS",
    "DEFAULT_HISTORY_RETRY_DELAY",
    "DEFAULT_HISTORY_BACKOFF_MULTIPLIER",
    "HistoryReplayConfig",
]

DEFAULT_HISTORY_MAX_BARS_PER_REQUEST = 100_000
DEFAULT_HISTORY_MAX_SPAN = timedelta(days=30)
DEFAULT_HISTORY_RETRY_ATTEMPTS = 3
DEFAULT_HISTORY_RETRY_DELAY = 2.0
DEFAULT_HISTORY_BACKOFF_MULTIPLIER = 2.0


@dataclass(frozen=True)
class HistoryReplayConfig:
    """Configuration for chunked historical replay requests."""

    max_bars_per_request: int = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST
    max_span: timedelta = DEFAULT_HISTORY_MAX_SPAN
    retry_attempts: int = DEFAULT_HISTORY_RETRY_ATTEMPTS
    retry_delay: float = DEFAULT_HISTORY_RETRY_DELAY
    backoff_multiplier: float = DEFAULT_HISTORY_BACKOFF_MULTIPLIER
