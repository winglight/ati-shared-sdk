"""Explicit policy and observation ports for the shared historical loop.

No permissive defaults: each consumer must supply its validated window,
calendar and quantity policies. Cloud research guards remain a Cloud adapter.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Protocol


class HistoricalSessionPolicy(Protocol):
    def liquidation(self, *args: Any, **kwargs: Any) -> Any: ...
    def is_bar_open_liquidation(self, *args: Any, **kwargs: Any) -> bool: ...
    def liquidation_evidence(self, *args: Any, **kwargs: Any) -> Any: ...
    def pending_entry_allowed(self, *args: Any, **kwargs: Any) -> bool: ...
    def entry_time(self, *args: Any, **kwargs: Any) -> datetime | None: ...
    def runtime_context(self, *args: Any, **kwargs: Any) -> Any: ...
    def assert_complete(self, *args: Any, **kwargs: Any) -> None: ...


@dataclass(frozen=True)
class HistoricalReplayPolicies:
    session_policy: HistoricalSessionPolicy
    frozen_entry_quantities: Callable[..., Any]
    session_equity_factory: Callable[..., Any]
    overnight_equity_allowed: Callable[..., bool]
    trading_timezone: Callable[..., str]
    daily_entry_limit: Callable[..., float]
    normalize_utc_datetime: Callable[..., Any]
    update_replay_progress: Callable[..., None]
    replay_bar_status: Callable[..., str]
