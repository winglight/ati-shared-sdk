"""Runtime telemetry collection for DOM-driven strategies."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, MutableMapping, Optional

from ati_shared_sdk.common.strategy_types import StrategyIdentifier, normalize_strategy_identifier

__all__ = ["DomRuntimeTelemetryService"]


LOGGER = logging.getLogger(__name__)


def _serialise_timestamp(timestamp: datetime | None) -> str | None:
    if timestamp is None:
        return None
    try:
        if timestamp.tzinfo is None:
            local_tz = datetime.now().astimezone().tzinfo or timezone.utc
            timestamp = timestamp.replace(tzinfo=local_tz).astimezone(timezone.utc)
        else:
            timestamp = timestamp.astimezone(timezone.utc)
        return timestamp.isoformat()
    except Exception:
        return timestamp.replace(tzinfo=timezone.utc).isoformat()


@dataclass(slots=True)
class _LogEntry:
    """Internal representation of a telemetry log entry."""

    id: str
    level: str
    tone: str
    timestamp: datetime
    message: str
    details: Mapping[str, Any] | None

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": self.id,
            "level": self.level,
            "tone": self.tone,
            "timestamp": _serialise_timestamp(self.timestamp),
            "message": self.message,
        }
        if self.details is not None:
            payload["details"] = dict(self.details)
        return payload


@dataclass(slots=True)
class _SubscriptionStatus:
    """Represents a single market data subscription status entry."""

    symbol: str | None
    interval: str | None
    subscribed_at: datetime
    refreshed_at: datetime | None = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "interval": self.interval,
            "subscribed_at": _serialise_timestamp(self.subscribed_at),
            "refreshed_at": _serialise_timestamp(self.refreshed_at),
        }


@dataclass(slots=True)
class _SignalTimelineEntry:
    """Represents a single signal emitted by a strategy."""

    stage: str | None
    side: str
    quantity: float | None
    risk: Mapping[str, Any] | None
    timestamp: datetime
    notes: str | None = None

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "stage": self.stage,
            "side": self.side,
            "quantity": self.quantity,
            "timestamp": _serialise_timestamp(self.timestamp),
        }
        if self.risk is not None:
            payload["risk"] = dict(self.risk)
        if self.notes:
            payload["notes"] = self.notes
        return payload


@dataclass(slots=True)
class _DataPushState:
    """Represents per-subscription telemetry data push state."""

    symbol: str
    interval: str | None = None
    subscription_id: str | None = None
    last_data_at: datetime | None = None
    last_event_at: datetime | None = None
    status_reason: str | None = None
    status_cause: str | None = None
    status_cause_code: str | None = None
    status_cause_at: datetime | None = None

    def as_dict(
        self, *, data_label: str | None, data_label_display: str | None
    ) -> Dict[str, Any]:
        payload = {
            "symbol": self.symbol,
            "interval": self.interval,
            "subscription": self.subscription_id,
            "last_data_timestamp": _serialise_timestamp(self.last_data_at),
            "last_event_timestamp": _serialise_timestamp(self.last_event_at),
            "status_reason": self.status_reason,
            "status_cause": self.status_cause,
            "status_cause_code": self.status_cause_code,
            "status_cause_at": _serialise_timestamp(self.status_cause_at),
        }
        if data_label is not None:
            payload["data_label"] = data_label
            payload["data_label_display"] = data_label_display
        return payload


@dataclass(slots=True)
class _ProcessingStep:
    """Represents a processing log entry captured during on_market_event."""

    step: str
    metric: float | str | None
    threshold: float | str | None
    comparison: str | None
    passed: bool | None
    stage: str | None
    timestamp: datetime
    details: Mapping[str, Any] | None = None

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "step": self.step,
            "metric": self.metric,
            "threshold": self.threshold,
            "comparison": self.comparison,
            "passed": self.passed,
            "stage": self.stage,
            "timestamp": _serialise_timestamp(self.timestamp),
        }
        if self.details is not None:
            payload["details"] = dict(self.details)
        return payload


@dataclass(slots=True)
class _Session:
    """Mutable session state for an individual strategy."""

    strategy_id: StrategyIdentifier
    subscription_id: str | None
    symbol: str | None
    start_time: datetime
    data_label: str = "DOM"
    active: bool = True
    last_dom_at: datetime | None = None
    last_payload_at: datetime | None = None
    processed_count: int = 0
    threshold_hits: int = 0
    buy_signals: int = 0
    sell_signals: int = 0
    status_reason: str | None = None
    status_cause: str | None = None
    status_cause_code: str | None = None
    status_cause_at: datetime | None = None
    initial_status_reason: str = "Awaiting first DOM snapshot"
    initial_status_cause: str = "Awaiting first DOM snapshot"
    initial_status_code: str = "awaiting_data"
    stale_status_template: str = "No {data_label} data received for {seconds} seconds"
    stop_loss_enabled: bool = False
    stop_loss_price: float | None = None
    take_profit_enabled: bool = False
    take_profit_price: float | None = None
    _log_sequence: int = 0
    _logs: List[_LogEntry] = field(default_factory=list)
    stale_logged: bool = False
    phases: Dict[str, "_PhaseState"] = field(default_factory=dict)
    subscriptions: List[_SubscriptionStatus] = field(default_factory=list)
    signal_timeline: List[_SignalTimelineEntry] = field(default_factory=list)
    processing_log: List[_ProcessingStep] = field(default_factory=list)
    data_pushes: Dict[str, _DataPushState] = field(default_factory=dict)

    def append_log(self, entry: _LogEntry, *, max_logs: int) -> None:
        self._logs.append(entry)
        if len(self._logs) > max_logs:
            # Retain only the latest ``max_logs`` entries.
            self._logs[:] = self._logs[-max_logs:]

    def next_log_id(self) -> str:
        self._log_sequence += 1
        return str(self._log_sequence)

    def iter_logs(self) -> List[_LogEntry]:
        return list(self._logs)

    def get_phase(self, name: str) -> "_PhaseState":
        phase = self.phases.get(name)
        if phase is None:
            phase = _PhaseState(name=name)
            self.phases[name] = phase
        return phase

    def iter_phases(self) -> List["_PhaseState"]:
        return list(self.phases.values())

    def upsert_subscription(self, entry: _SubscriptionStatus) -> None:
        for idx, current in enumerate(self.subscriptions):
            if current.symbol == entry.symbol and current.interval == entry.interval:
                self.subscriptions[idx] = entry
                return
        self.subscriptions.append(entry)

    @staticmethod
    def _data_push_key(symbol: str, interval: str | None) -> str:
        token = interval.strip() if isinstance(interval, str) and interval.strip() else ""
        return f"{symbol}::{token}" if token else symbol

    def get_data_push_state(
        self, symbol: str, interval: str | None = None
    ) -> _DataPushState:
        key = self._data_push_key(symbol, interval)
        entry = self.data_pushes.get(key)
        if entry is None:
            entry = _DataPushState(symbol=symbol, interval=interval)
            self.data_pushes[key] = entry
        return entry

    def append_signal(self, entry: _SignalTimelineEntry, *, max_logs: int) -> None:
        self.signal_timeline.append(entry)
        if len(self.signal_timeline) > max_logs:
            self.signal_timeline[:] = self.signal_timeline[-max_logs:]

    def append_processing_step(self, entry: _ProcessingStep, *, max_logs: int) -> None:
        self.processing_log.append(entry)
        if len(self.processing_log) > max_logs:
            self.processing_log[:] = self.processing_log[-max_logs:]


@dataclass(slots=True)
class _PhaseState:
    """Holds telemetry data for a logical phase of the strategy."""

    name: str
    status: str | None = None
    status_code: str | None = None
    status_reason: str | None = None
    status_cause: str | None = None
    status_cause_code: str | None = None
    status_at: datetime | None = None
    status_details: Mapping[str, Any] | None = None
    metrics: Dict[str, Any] = field(default_factory=dict)
    _logs: List[_LogEntry] = field(default_factory=list)

    def set_status(
        self,
        *,
        status: str | None,
        status_code: str | None,
        status_reason: str | None,
        status_cause: str | None,
        status_cause_code: str | None,
        status_at: datetime | None,
        status_details: Mapping[str, Any] | None,
    ) -> None:
        self.status = status
        self.status_code = status_code
        self.status_reason = status_reason
        self.status_cause = status_cause
        self.status_cause_code = status_cause_code
        self.status_at = status_at
        self.status_details = status_details

    def update_metrics(self, updates: Mapping[str, Any]) -> None:
        if not updates:
            return
        self.metrics.update(updates)

    def append_log(self, entry: _LogEntry, *, max_logs: int) -> None:
        self._logs.append(entry)
        if len(self._logs) > max_logs:
            self._logs[:] = self._logs[-max_logs:]

    def iter_logs(self) -> List[_LogEntry]:
        return list(self._logs)

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "status_code": self.status_code,
            "status_reason": self.status_reason,
            "status_cause": self.status_cause,
            "status_cause_code": self.status_cause_code,
            "status_at": _serialise_timestamp(self.status_at),
            "metrics": dict(self.metrics),
            "logs": [entry.as_dict() for entry in self.iter_logs()],
        }
        if self.status_details is not None:
            payload["status_details"] = dict(self.status_details)
        return payload


class DomRuntimeTelemetryService:
    """Collects and exposes runtime telemetry for DOM subscription strategies."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        stale_after: timedelta | float = timedelta(seconds=5),
        max_logs: int = 20,
    ) -> None:
        self._clock = clock or self._default_clock
        if isinstance(stale_after, (int, float)):
            stale_after = timedelta(seconds=float(stale_after))
        if stale_after <= timedelta(0):
            raise ValueError("stale_after must be positive")
        if max_logs <= 0:
            raise ValueError("max_logs must be positive")
        self._stale_after = stale_after
        self._max_logs = max_logs
        self._sessions: MutableMapping[StrategyIdentifier, _Session] = {}
        self._default_data_label = "DOM"
        self._default_initial_status = "Awaiting first DOM snapshot"
        self._default_stale_template = "No {data_label} data received for {seconds} seconds"
        self._default_initial_code = "awaiting_data"
        self._on_update: Callable[[], Awaitable[None] | None] | None = None

    @staticmethod
    def _default_clock() -> datetime:
        now = datetime.now(timezone.utc)
        return now

    def _now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        else:
            current = current.astimezone(timezone.utc)
        return current

    def start_session(
        self,
        strategy_id: StrategyIdentifier,
        *,
        subscription_id: str | None = None,
        symbol: str | None = None,
    ) -> None:
        """Start a telemetry session for the given strategy."""

        now = self._now()
        key = self._normalise_strategy_id(strategy_id)
        session = _Session(
            strategy_id=key,
            subscription_id=subscription_id,
            symbol=symbol,
            start_time=now,
            data_label=self._default_data_label,
            status_reason=self._default_initial_status,
            status_cause=self._default_initial_status,
            status_cause_code=self._default_initial_code,
            status_cause_at=now,
            initial_status_reason=self._default_initial_status,
            initial_status_cause=self._default_initial_status,
            initial_status_code=self._default_initial_code,
            stale_status_template=self._default_stale_template,
        )
        self._sessions[key] = session
        self.log_event(
            key,
            f"{session.data_label} telemetry session started",
            level="INFO",
            tone="neutral",
        )

    def stop_session(
        self, strategy_id: StrategyIdentifier, *, reason: str | None = None
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        session.active = False
        stop_reason = reason or f"{session.data_label} telemetry session stopped"
        session.status_reason = stop_reason
        self.log_event(
            key,
            session.status_reason,
            level="INFO",
            tone="neutral",
        )

    def record_data_event(
        self,
        strategy_id: StrategyIdentifier,
        *,
        timestamp: datetime | None = None,
        subscription_id: str | None = None,
        symbol: str | None = None,
        interval: str | None = None,
        data_label: str | None = None,
    ) -> datetime:
        """Record receipt of data for the given strategy.

        The method updates the common counters, clears any pending data status,
        and returns the receipt timestamp. It is intended to be reused by other
        APIs that track data arrival.
        """

        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        session.active = True
        now = self._now()
        event_ts = self._normalise_timestamp(timestamp) if timestamp else now
        session.last_dom_at = event_ts
        session.last_payload_at = now
        session.processed_count += 1
        if subscription_id is not None:
            session.subscription_id = subscription_id
        normalised_label = self._normalise_data_label(data_label)
        if normalised_label is not None:
            previous_label = session.data_label
            if normalised_label != previous_label:
                session.data_label = normalised_label
                self._update_session_label_logs(session, previous_label)
        if symbol is not None:
            session.symbol = symbol
            data_state = session.get_data_push_state(symbol, interval)
            if subscription_id is not None:
                data_state.subscription_id = subscription_id
            if interval is not None:
                data_state.interval = interval
            data_state.last_data_at = event_ts
            data_state.last_event_at = now
            data_state.status_reason = None
            data_state.status_cause = None
            data_state.status_cause_code = None
            data_state.status_cause_at = None
        session.status_reason = None
        self._clear_status_cause(session)
        session.stale_logged = False
        self._notify_update()
        return now

    def record_dom_snapshot(
        self,
        strategy_id: StrategyIdentifier,
        *,
        timestamp: datetime | None = None,
        subscription_id: str | None = None,
        symbol: str | None = None,
    ) -> None:
        self.record_data_event(
            strategy_id,
            timestamp=timestamp,
            subscription_id=subscription_id,
            symbol=symbol,
        )

    def record_subscription_status(
        self,
        strategy_id: StrategyIdentifier,
        *,
        symbol: str | None,
        interval: str | None,
        subscribed_at: datetime | None = None,
        refreshed_at: datetime | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._sessions.get(key)
        if session is None:
            return
        subscribed_ts = self._normalise_timestamp(subscribed_at) if subscribed_at else self._now()
        refreshed_ts = self._normalise_timestamp(refreshed_at) if refreshed_at else None
        entry = _SubscriptionStatus(
            symbol=symbol,
            interval=interval,
            subscribed_at=subscribed_ts,
            refreshed_at=refreshed_ts,
        )
        session.upsert_subscription(entry)
        self._notify_update()

    def record_data_status_issue(
        self,
        strategy_id: StrategyIdentifier,
        *,
        message: str,
        code: str,
        symbol: str | None = None,
        interval: str | None = None,
        subscription_id: str | None = None,
        timestamp: datetime | None = None,
        data_label: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Record a backend-detected data ingestion issue for live push snapshots."""

        key = self._normalise_strategy_id(strategy_id)
        session = self._sessions.get(key)
        # Subscription validation can fail before a runtime session starts.
        # Coordinator health retains that failure; telemetry must not add a
        # secondary exception while recording it.
        if session is None:
            return
        ts = self._normalise_timestamp(timestamp)
        normalised_label = self._normalise_data_label(data_label)
        if normalised_label is not None:
            previous_label = session.data_label
            session.data_label = normalised_label
            if previous_label != normalised_label:
                self._update_session_label_logs(session, previous_label)
        if symbol is not None:
            session.symbol = symbol
            data_state = session.get_data_push_state(symbol, interval)
            data_state.status_reason = message
            data_state.status_cause = message
            data_state.status_cause_code = code
            data_state.status_cause_at = ts
            data_state.last_event_at = ts
            if subscription_id is not None:
                data_state.subscription_id = subscription_id
            if interval is not None:
                data_state.interval = interval
        elif session.symbol is not None:
            data_state = session.get_data_push_state(session.symbol, interval)
            data_state.status_reason = message
            data_state.status_cause = message
            data_state.status_cause_code = code
            data_state.status_cause_at = ts
            data_state.last_event_at = ts
        session.status_reason = message
        self._set_status_cause(session, message, code, ts)
        entry = _LogEntry(
            id=session.next_log_id(),
            level="WARN",
            tone="warning",
            timestamp=ts,
            message=message,
            details=details,
        )
        session.append_log(entry, max_logs=self._max_logs)
        self._notify_update()

    def record_threshold_hit(self, strategy_id: StrategyIdentifier) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        session.threshold_hits += 1
        self._notify_update()

    def record_signal(
        self,
        strategy_id: StrategyIdentifier,
        side: str,
        *,
        stage: str | None = None,
        quantity: float | int | None = None,
        risk: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        notes: str | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        normalised = side.upper()
        if normalised == "BUY":
            session.buy_signals += 1
        elif normalised == "SELL":
            session.sell_signals += 1
        else:
            raise ValueError(f"Unsupported signal side: {side!r}")
        ts = self._normalise_timestamp(timestamp)
        entry = _SignalTimelineEntry(
            stage=stage,
            side=normalised,
            quantity=float(quantity) if quantity is not None else None,
            risk=risk,
            timestamp=ts,
            notes=notes,
        )
        session.append_signal(entry, max_logs=self._max_logs)
        self._notify_update()

    def log_processing_step(
        self,
        strategy_id: StrategyIdentifier,
        *,
        step: str,
        metric: float | str | None = None,
        threshold: float | str | None = None,
        comparison: str | None = None,
        passed: bool | None = None,
        stage: str | None = None,
        timestamp: datetime | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        ts = self._normalise_timestamp(timestamp)
        entry = _ProcessingStep(
            step=step,
            metric=metric,
            threshold=threshold,
            comparison=comparison,
            passed=passed,
            stage=stage,
            timestamp=ts,
            details=details,
        )
        session.append_processing_step(entry, max_logs=self._max_logs)
        self._notify_update()

    def clear_phase_logs(self, strategy_id: StrategyIdentifier, phase: str) -> None:
        """Drop all phase log entries for the provided phase."""
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        phase_state = session.get_phase(phase)
        phase_state._logs.clear()
        self._notify_update()

    def record_stop_levels(
        self,
        strategy_id: StrategyIdentifier,
        *,
        stop_loss_enabled: bool | None = None,
        stop_loss_price: float | None = None,
        take_profit_enabled: bool | None = None,
        take_profit_price: float | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        if stop_loss_enabled is not None:
            session.stop_loss_enabled = stop_loss_enabled
        if stop_loss_price is not None or stop_loss_enabled is False:
            session.stop_loss_price = stop_loss_price
        if take_profit_enabled is not None:
            session.take_profit_enabled = take_profit_enabled
        if take_profit_price is not None or take_profit_enabled is False:
            session.take_profit_price = take_profit_price
        self._notify_update()

    def log_event(
        self,
        strategy_id: StrategyIdentifier,
        message: str,
        *,
        level: str = "INFO",
        tone: str = "neutral",
        details: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
        phase: str | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        ts = self._normalise_timestamp(timestamp)
        entry = _LogEntry(
            id=session.next_log_id(),
            level=level,
            tone=tone,
            timestamp=ts,
            message=message,
            details=details,
        )
        if phase is None:
            session.append_log(entry, max_logs=self._max_logs)
        else:
            phase_state = session.get_phase(phase)
            phase_state.append_log(entry, max_logs=self._max_logs)
            self._notify_update()
            return
        level_upper = level.upper()
        if level_upper in {"WARN", "WARNING"}:
            self._set_status_cause(session, message, "warning", ts)
        elif level_upper in {"ERROR", "CRITICAL"}:
            self._set_status_cause(session, message, "error", ts)
        self._notify_update()

    def set_phase_status(
        self,
        strategy_id: StrategyIdentifier,
        phase: str,
        *,
        status: str | None,
        status_code: str | None = None,
        status_reason: str | None = None,
        status_cause: str | None = None,
        status_cause_code: str | None = None,
        status_details: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        phase_state = session.get_phase(phase)
        ts = self._normalise_timestamp(timestamp) if timestamp is not None else self._now()
        phase_state.set_status(
            status=status,
            status_code=status_code,
            status_reason=status_reason,
            status_cause=status_cause,
            status_cause_code=status_cause_code,
            status_at=ts,
            status_details=status_details,
        )
        self._notify_update()

    def update_phase_metrics(
        self,
        strategy_id: StrategyIdentifier,
        phase: str,
        updates: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        phase_state = session.get_phase(phase)
        combined: Dict[str, Any] = {}
        if updates:
            combined.update(dict(updates))
        if kwargs:
            combined.update(kwargs)
        phase_state.update_metrics(combined)
        self._notify_update()

    def snapshot_all(self) -> Mapping[str, Any]:
        snapshots: Dict[str, Any] = {}
        for key in list(self._sessions.keys()):
            try:
                snapshots[key] = self.snapshot(key)
            except KeyError:
                continue
        return snapshots

    def snapshot(self, strategy_id: StrategyIdentifier) -> Mapping[str, Any]:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        now = self._now()
        receiving, awaiting, reason, cause, cause_code = self._compute_data_status(session, now)
        if reason is not None:
            session.status_reason = reason
            if awaiting and session.last_dom_at is not None and not session.stale_logged:
                entry = _LogEntry(
                    id=session.next_log_id(),
                    level="WARN",
                    tone="warning",
                    timestamp=now,
                    message=reason,
                    details={"symbol": session.symbol} if session.symbol else None,
                )
                session.append_log(entry, max_logs=self._max_logs)
                session.stale_logged = True
        elif session.status_reason is not None and receiving:
            session.status_reason = None
        if cause is not None and cause_code is not None:
            self._set_status_cause(session, cause, cause_code, now)
        data_label = (session.data_label or "").strip() or None
        data_label_display = (
            self._humanise_data_label(data_label) if data_label is not None else None
        )
        summary = {
            "is_receiving_data": receiving,
            "awaiting_data": awaiting,
            "runtime_seconds": max((now - session.start_time).total_seconds(), 0.0),
            "processed_count": session.processed_count,
            "threshold_hits": session.threshold_hits,
            "buy_signals": session.buy_signals,
            "sell_signals": session.sell_signals,
        }
        if data_label is not None:
            summary["data_label"] = data_label
            summary["data_label_display"] = data_label_display
        data_push = {
            "symbol": session.symbol,
            "subscription": session.subscription_id,
            "last_data_timestamp": _serialise_timestamp(session.last_dom_at),
            "last_event_timestamp": _serialise_timestamp(session.last_payload_at),
            "status_reason": session.status_reason,
            "status_cause": session.status_cause,
            "status_cause_code": session.status_cause_code,
            "status_cause_at": _serialise_timestamp(session.status_cause_at),
        }
        if data_label is not None:
            data_push["data_label"] = data_label
            data_push["data_label_display"] = data_label_display
        data_pushes = {
            key: entry.as_dict(
                data_label=data_label,
                data_label_display=data_label_display,
            )
            for key, entry in sorted(session.data_pushes.items())
        }
        if session.symbol:
            preferred_entry = None
            for entry in data_pushes.values():
                if not isinstance(entry, dict):
                    continue
                if entry.get("symbol") != session.symbol:
                    continue
                if (
                    session.subscription_id is not None
                    and entry.get("subscription") == session.subscription_id
                ):
                    preferred_entry = entry
                    break
                if preferred_entry is None:
                    preferred_entry = entry
            if preferred_entry is not None:
                data_push = dict(preferred_entry)
        if not data_push and data_pushes:
            data_push = dict(next(iter(data_pushes.values())))
        stop_levels = {
            "stop_loss_enabled": session.stop_loss_enabled,
            "stop_loss_price": session.stop_loss_price,
            "take_profit_enabled": session.take_profit_enabled,
            "take_profit_price": session.take_profit_price,
        }
        logs = [entry.as_dict() for entry in session.iter_logs()]
        phases = [phase.as_dict() for phase in session.iter_phases()]
        subscriptions = [entry.as_dict() for entry in session.subscriptions]
        signal_timeline = [entry.as_dict() for entry in session.signal_timeline]
        processing_log = [entry.as_dict() for entry in session.processing_log]
        return {
            "summary": summary,
            "data_push": data_push,
            "data_pushes": data_pushes,
            "stop_levels": stop_levels,
            "logs": logs,
            "phases": phases,
            "phase_states": list(phases),
            "subscriptions": subscriptions,
            "signals": signal_timeline,
            "processing_log": processing_log,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _require_session(self, strategy_id: StrategyIdentifier) -> _Session:
        session = self._sessions.get(strategy_id)
        if session is None:
            raise KeyError(f"No telemetry session for strategy {strategy_id!r}")
        return session

    def _normalise_strategy_id(
        self, strategy_id: StrategyIdentifier
    ) -> StrategyIdentifier:
        identifier = normalize_strategy_identifier(strategy_id)
        if identifier is None:
            raise ValueError("strategy identifier cannot be empty")
        return identifier

    def _normalise_timestamp(self, timestamp: datetime | None) -> datetime:
        if timestamp is None:
            return self._now()
        try:
            if timestamp.tzinfo is None:
                local_tz = datetime.now().astimezone().tzinfo or timezone.utc
                result = timestamp.replace(tzinfo=local_tz).astimezone(timezone.utc)
            else:
                result = timestamp.astimezone(timezone.utc)
            try:
                LOGGER.debug(
                    "strategy.runtime.ts.normalize input=%r tzinfo=%r local_tz=%r utc=%s",
                    timestamp,
                    getattr(timestamp, "tzinfo", None),
                    datetime.now().astimezone().tzinfo or timezone.utc,
                    result.isoformat(),
                )
            except Exception:
                pass
            return result
        except Exception:
            return (timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp.astimezone(timezone.utc))

    def _normalise_data_label(self, label: str | None) -> str | None:
        if label is None:
            return None
        token = label.strip().lower()
        if not token:
            return None
        if token in {"bar", "bars", "kline", "candle", "candles"}:
            return "bar"
        if token in {"dom", "depth", "order_book", "orderbook", "book"}:
            return "dom"
        if token in {"ticker", "tick", "quote", "quotes"}:
            return "ticker"
        if token in {"news_signal", "news"}:
            return "news_signal"
        return token

    def _compute_data_status(
        self, session: _Session, now: datetime
    ) -> tuple[bool, bool, Optional[str], Optional[str], Optional[str]]:
        if not session.active:
            return (
                False,
                False,
                session.status_reason,
                session.status_cause,
                session.status_cause_code,
            )
        if session.last_dom_at is None:
            return (
                False,
                True,
                session.initial_status_reason,
                session.initial_status_cause,
                session.initial_status_code,
            )
        last_activity_at = session.last_payload_at or session.last_dom_at
        delta = now - last_activity_at
        if delta > self._stale_after:
            seconds = round(delta.total_seconds(), 1)
            message = session.stale_status_template.format(
                seconds=seconds,
                data_label=session.data_label,
            )
            return (
                False,
                True,
                message,
                message,
                "stale_data",
            )
        return True, False, None, None, None

    def set_initial_status(
        self,
        strategy_id: StrategyIdentifier,
        *,
        reason: str | None = None,
        cause: str | None = None,
        code: str | None = None,
        stale_template: str | None = None,
        data_label: str | None = None,
        timestamp: datetime | None = None,
    ) -> None:
        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        previous_label = session.data_label
        if reason is not None:
            session.initial_status_reason = reason
        if cause is not None:
            session.initial_status_cause = cause
        elif reason is not None:
            session.initial_status_cause = reason
        if code is not None:
            session.initial_status_code = code
        if stale_template is not None:
            session.stale_status_template = stale_template
        if data_label is not None:
            session.data_label = data_label
        if data_label is not None and data_label != previous_label:
            self._update_session_label_logs(session, previous_label)
        if session.last_dom_at is None:
            ts = (
                self._normalise_timestamp(timestamp)
                if timestamp is not None
                else self._now()
            )
            self._set_status_cause(
                session,
                session.initial_status_cause,
                session.initial_status_code,
                ts,
            )
            session.status_reason = session.initial_status_reason
        self._notify_update()

    def _update_session_label_logs(
        self, session: _Session, previous_label: str
    ) -> None:
        old_start = f"{previous_label} telemetry session started"
        new_start = f"{session.data_label} telemetry session started"
        for entry in session._logs:
            if entry.message == old_start:
                entry.message = new_start
        old_stop = f"{previous_label} telemetry session stopped"
        new_stop = f"{session.data_label} telemetry session stopped"
        for entry in session._logs:
            if entry.message == old_stop:
                entry.message = new_stop

    # Convenience for tests to clear sessions
    def reset(self) -> None:
        self._sessions.clear()
        self._notify_update()

    def _set_status_cause(
        self,
        session: _Session,
        cause: str,
        code: str,
        timestamp: datetime,
    ) -> None:
        if (
            session.status_cause == cause
            and session.status_cause_code == code
            and session.status_cause_at is not None
        ):
            return
        session.status_cause = cause
        session.status_cause_code = code
        session.status_cause_at = timestamp

    def _clear_status_cause(self, session: _Session) -> None:
        session.status_cause = None
        session.status_cause_code = None
        session.status_cause_at = None

    def clear_status_cause(self, strategy_id: StrategyIdentifier) -> None:
        """Explicitly clear the current status cause for the given strategy."""

        key = self._normalise_strategy_id(strategy_id)
        session = self._require_session(key)
        self._clear_status_cause(session)
        session.status_reason = None
        self._notify_update()

    def set_update_callback(
        self, callback: Callable[[], Awaitable[None] | None] | None
    ) -> None:
        """Register a callback invoked when telemetry state mutates."""

        self._on_update = callback

    async def _invoke_update_callback(self) -> None:
        callback = self._on_update
        if callback is None:
            return
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception:
            LOGGER.exception("Failed to execute telemetry update callback")

    def _notify_update(self) -> None:
        if self._on_update is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            callback = self._on_update
            if callback is None:
                return
            try:
                result = callback()
                if inspect.isawaitable(result):
                    asyncio.run(result)
            except Exception:
                LOGGER.exception("Failed to execute telemetry update callback")
            return
        coro = self._invoke_update_callback()
        try:
            loop.create_task(coro)
        except RuntimeError:
            try:
                asyncio.run(coro)
            except RuntimeError:
                try:
                    coro.close()
                except Exception:
                    pass

    def _humanise_data_label(self, label: str | None) -> str | None:
        if label is None:
            return None
        candidate = label.strip()
        if not candidate:
            return None
        # Replace common separators with spaces while preserving acronyms.
        parts = [
            part
            for part in re.split(r"[-_/]+", candidate)
            if part.strip()
        ]
        if not parts:
            return candidate
        if all(part.isupper() for part in parts):
            return " ".join(parts)
        humanised = " ".join(
            part if part.isupper() else part.capitalize()
            for part in parts
        )
        return humanised or candidate
