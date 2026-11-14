"""Opt-in source session entry counts, separate from account/daily Risk.

The existing audited CME calendar owns session boundaries and matching pauses.
Its labels are Chicago 17:00 grouping dates, NOT CME holiday trade dates. A
session's matching intervals share one counter. This module grants no order,
research, or calendar authority and does not replace a daily Risk budget.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
import math
from threading import RLock
from typing import Any, Literal, Annotated, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator
from zoneinfo import ZoneInfo

from .session_risk import session_utc


class SourceSessionNotTradable(ValueError):
    """A verified calendar closure, not missing or corrupt calendar evidence."""


def _stamp(value: Any) -> str:
    return session_utc(value).isoformat().replace('+00:00', 'Z')


def _hash(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode()).hexdigest()


class MatchingInterval(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    startTime: str
    endTime: str

    _clock = field_validator('startTime', 'endTime', mode='before')(_stamp)

    @model_validator(mode='after')
    def ordered(self):
        if session_utc(self.startTime) >= session_utc(self.endTime):
            raise ValueError('source_session_interval_invalid')
        return self


class SourceSessionWindow(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    date: str
    sessionOpen: str
    sessionClose: str
    matchingIntervals: list[MatchingInterval] = Field(min_length=1, max_length=8)
    startTime: str | None = None
    endTime: str | None = None

    @field_validator('date')
    @classmethod
    def valid_date(cls, value):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError('source_session_date_invalid')
        return value

    @field_validator('sessionOpen', 'sessionClose', 'startTime', 'endTime', mode='before')
    @classmethod
    def aware_clock(cls, value):
        return None if value is None else _stamp(value)

    @model_validator(mode='after')
    def valid_intervals(self):
        opened, closed = session_utc(self.sessionOpen), session_utc(self.sessionClose)
        if opened >= closed:
            raise ValueError('source_session_bounds_invalid')
        if (self.startTime is not None and self.startTime != self.sessionOpen
                or self.endTime is not None and self.endTime != self.sessionClose):
            raise ValueError('source_session_label_bounds_changed')
        intervals = [(session_utc(i.startTime), session_utc(i.endTime)) for i in self.matchingIntervals]
        if (intervals[0][0] != opened or intervals[-1][1] != closed
                or any(left < opened or right > closed for left, right in intervals)
                or any(a[1] >= b[0] for a, b in zip(intervals, intervals[1:]))):
            raise ValueError('source_session_intervals_invalid')
        return self

    def identity(self):
        return {'date': self.date, 'sessionOpen': self.sessionOpen,
                'sessionClose': self.sessionClose,
                'matchingIntervals': [i.model_dump(mode='json') for i in self.matchingIntervals]}


class StrategySessionEntryLimit(BaseModel):
    """Frozen source contract; no changes to existing daily-limit wire fields."""
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    schemaVersion: Literal['strategy-session-entry-limit.v1']
    maxFilledEntriesPerSession: int = Field(gt=0)
    timezone: Literal['America/Chicago']
    instrumentId: Literal['future.MNQ', 'future.NQ', 'future.MES', 'future.ES']
    calendarProfile: Literal['CME_EQUITY_GLOBEX_ETH']
    calendarVersion: str = Field(min_length=1)
    calendarEvidenceHash: str = Field(pattern=r'^[0-9a-f]{64}$')
    sessions: list[SourceSessionWindow] = Field(min_length=1, max_length=10000)

    @model_validator(mode='after')
    def ordered_sessions(self):
        if (len({s.date for s in self.sessions}) != len(self.sessions)
                or any(session_utc(a.sessionClose) > session_utc(b.sessionOpen)
                       for a, b in zip(self.sessions, self.sessions[1:]))
                or any(a.date >= b.date for a, b in zip(self.sessions, self.sessions[1:]))):
            raise ValueError('source_session_calendar_order_invalid')
        return self

    def require_window(self, symbols, start, end):
        """Verify every applicable frozen row against the existing calendar owner.

        The independently audited owner defines supported dates. Never broaden
        its evidence bounds, fill calendar gaps, or certify synthetic schedules.
        """
        from .market_data.cme_calendar import cme_equity_matching_sessions
        expected_symbol = self.instrumentId.split('.', 1)[1]
        if list(symbols) != [expected_symbol]:
            raise ValueError('source_session_single_instrument_required')
        start, end = session_utc(start), session_utc(end)
        expected = cme_equity_matching_sessions(self.instrumentId, start, end)
        if (self.calendarVersion != expected['calendarVersion']
                or self.calendarEvidenceHash != expected['evidenceHash']):
            raise ValueError('source_session_calendar_identity_changed')
        actual = [s.identity() for s in self.sessions
                  if session_utc(s.sessionOpen) < end and session_utc(s.sessionClose) > start]
        required = [SourceSessionWindow.model_validate(s).identity() for s in expected['sessions']]
        if not required or actual != required:
            raise ValueError('source_session_calendar_coverage_changed')

    def next_open_time(self, signal: Mapping[str, Any], created_at: Any) -> datetime:
        from .order_lifecycle import _exact_next_open_epoch
        epoch = _exact_next_open_epoch(signal, session_utc(created_at))
        if epoch is None:
            raise ValueError('source session entry count requires exact_next_open.v1')
        return datetime.fromtimestamp(epoch, tz=UTC)

    @property
    def policy_hash(self):
        return _hash(self.model_dump(mode='json', exclude_none=True))


class ObservedStrategySessionEntryLimit(BaseModel):
    """Explicit local reset grouping of actual fills, not a trading calendar.

    No quote/session/holiday is manufactured. A real bar is the only fill
    opportunity. Chicago 17:00 labels remain stable across midnight and DST;
    breaks and missing observations do not create/reset extra sessions.
    """
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    schemaVersion: Literal['strategy-session-entry-limit.v2']
    maxFilledEntriesPerSession: int = Field(gt=0)
    timezone: Literal['America/Chicago']
    sessionStartTime: Literal['17:00']
    instrumentId: Literal['future.MNQ', 'future.NQ', 'future.MES', 'future.ES']

    def require_window(self, symbols, start, end):
        if list(symbols) != [self.instrumentId.split('.', 1)[1]]:
            raise ValueError('source_session_single_instrument_required')
        if session_utc(start) >= session_utc(end):
            raise ValueError('source_session_bounds_invalid')

    def session_key(self, timestamp):
        local = session_utc(timestamp).astimezone(ZoneInfo(self.timezone))
        return (local.date() if local.hour >= 17 else local.date() - timedelta(days=1)).isoformat()

    def next_open_time(self, signal, created_at):
        # An explicit exact clock remains exact. Observed-open admission is
        # deferred by the shared replay owner until the actual opening quote.
        from .order_lifecycle import _exact_next_open_epoch
        epoch = _exact_next_open_epoch(signal, session_utc(created_at))
        if epoch is None:
            raise ValueError('source session entry count requires a next-open clock')
        return datetime.fromtimestamp(epoch, tz=UTC)

    @property
    def policy_hash(self):
        return _hash(self.model_dump(mode='json', exclude_none=True))


StrategySessionEntryPolicy = Annotated[
    Union[StrategySessionEntryLimit, ObservedStrategySessionEntryLimit],
    Field(discriminator='schemaVersion')]


class SourceSessionEntryBudget:
    """Order-idempotent source ledger; reservations are not confirmed fills.

    Pending orders retain capacity until explicitly released, even if the next
    session begins. Admission must be checked at the intended fill clock. Fills
    are counted by their actual clock; never by a signal/submission date. As in
    FilledEntryBudget, record_fill records actual facts, not order permission.
    """
    def __init__(self, policy: StrategySessionEntryPolicy | Mapping[str, Any]):
        # Revalidate/deep-copy: Pydantic frozen models can contain mutable lists.
        raw = policy.model_dump(mode='json') if isinstance(policy, (StrategySessionEntryLimit, ObservedStrategySessionEntryLimit)) else policy
        self.policy = TypeAdapter(StrategySessionEntryPolicy).validate_python(raw)
        self._policy_hash = self.policy.policy_hash
        self._limit = self.policy.maxFilledEntriesPerSession
        self._observed = isinstance(self.policy, ObservedStrategySessionEntryLimit)
        if self._observed:
            self._sessions = self._opens = self._intervals = ()
            self._dates = None
        else:
            from .market_data.cme_calendar import CME_EQUITY_EVIDENCE_START
            # The first complete session may open before the owner's inclusive
            # evidence start; retain its full boundaries without widening evidence.
            start = max(session_utc(self.policy.sessions[0].sessionOpen), CME_EQUITY_EVIDENCE_START)
            end = session_utc(self.policy.sessions[-1].sessionClose)
            self.policy.require_window([self.policy.instrumentId.split('.', 1)[1]], start, end)
            self._sessions = tuple(self.policy.sessions)
            self._opens = tuple(session_utc(s.sessionOpen) for s in self._sessions)
            self._intervals = tuple(tuple((session_utc(i.startTime), session_utc(i.endTime))
                                         for i in s.matchingIntervals) for s in self._sessions)
            self._dates = frozenset(s.date for s in self._sessions)
        self._filled: dict[str, str] = {}
        self._reserved: dict[str, str] = {}
        self._lock = RLock()

    def _session(self, timestamp):
        if self._observed:
            return self.policy.session_key(timestamp)
        moment = session_utc(timestamp)
        index = bisect_right(self._opens, moment) - 1
        if index < 0 or moment > session_utc(self._sessions[-1].sessionClose):
            raise ValueError('source_session_clock_outside_calendar')
        session = self._sessions[index]
        if not any(opened <= moment < closed for opened, closed in self._intervals[index]):
            raise SourceSessionNotTradable('source_session_clock_outside_matching_interval')
        # The unique date is an alias inside this exact policy/hash for the
        # verified open/close/interval identity, not timestamp.date() and not
        # the exchange's possibly multi-session holiday settlement trade date.
        return session.date

    def _valid_day(self, day):
        if not isinstance(day, str):
            return False
        if not self._observed:
            return day in self._dates
        try:
            return date.fromisoformat(day).isoformat() == day
        except ValueError:
            return False

    @staticmethod
    def _order(order_id):
        if not isinstance(order_id, str) or not order_id.strip() or len(order_id) > 191:
            raise ValueError('source_session_entry_order_id_invalid')
        return order_id

    def counts(self):
        with self._lock:
            return {day: sum(value == day for value in self._filled.values())
                    for day in set(self._filled.values())}

    def reserved_count(self, *, exclude_order_id=None):
        with self._lock:
            return sum(key != exclude_order_id for key in self._reserved)

    def has_capacity(self, timestamp, *, exclude_order_id=None):
        try:
            day = self._session(timestamp)
        except SourceSessionNotTradable:
            return False
        with self._lock:
            return (sum(value == day for value in self._filled.values())
                    + self.reserved_count(exclude_order_id=exclude_order_id)
                    < self._limit)

    def reserve(self, order_id, timestamp):
        key = self._order(order_id)
        try:
            day = self._session(timestamp)
        except SourceSessionNotTradable:
            return False
        with self._lock:
            if key in self._filled or key in self._reserved:
                return True  # Idempotency; this does not grant a second fill.
            if not self.has_capacity(timestamp):
                return False
            self._reserved[key] = day
            return True

    def record_fill(self, order_id, timestamp, quantity, entry=True):
        if type(entry) is not bool:
            raise ValueError('source_session_entry_fill_kind_invalid')
        if entry is not True:
            return False
        if type(quantity) not in (int, float) or not math.isfinite(quantity) or quantity < 0:
            raise ValueError('source_session_entry_fill_quantity_invalid')
        if quantity == 0:
            return False
        key, day = self._order(order_id), self._session(timestamp)
        with self._lock:
            self._reserved.pop(key, None)
            if key in self._filled:
                return False
            self._filled[key] = day
            return True

    def release(self, order_id):
        key = self._order(order_id)
        with self._lock:
            return self._reserved.pop(key, None) is not None

    def snapshot(self):
        with self._lock:
            return {'schemaVersion': ('source-session-entry-budget.v2' if self._observed else 'source-session-entry-budget.v1'),
                    'policyHash': self._policy_hash,
                    'firstFilledOrders': dict(self._filled),
                    'pendingReservations': dict(self._reserved)}

    @classmethod
    def restore(cls, snapshot, policy):
        result = cls(policy)
        if (not isinstance(snapshot, dict)
                or set(snapshot) != {'schemaVersion', 'policyHash', 'firstFilledOrders', 'pendingReservations'}
                or snapshot.get('schemaVersion') != ('source-session-entry-budget.v2' if result._observed else 'source-session-entry-budget.v1')
                or snapshot.get('policyHash') != result._policy_hash):
            raise ValueError('source_session_entry_checkpoint_binding_changed')
        for field, target in [('firstFilledOrders', '_filled'), ('pendingReservations', '_reserved')]:
            values = snapshot[field]
            if not isinstance(values, dict) or any(not result._valid_day(day) for day in values.values()):
                raise ValueError('source_session_entry_checkpoint_invalid')
            for key in values:
                result._order(key)
            setattr(result, target, dict(values))
        if result._filled.keys() & result._reserved.keys():
            raise ValueError('source_session_entry_checkpoint_overlap')
        if len(result._reserved) > result._limit:
            raise ValueError('source_session_entry_checkpoint_capacity_invalid')
        return result

    def __deepcopy__(self, memo):
        return self.restore(self.snapshot(), self.policy)
