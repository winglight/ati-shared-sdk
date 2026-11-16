"""Frozen scheduled closures for exact next-open orders.

This is an explicit execution input, never a calendar inferred from observed
bars. Only a contracted open exactly at a declared closure boundary is moved.
Unlisted gaps and missing reopen quotes retain the strict lifecycle failure.
"""
from __future__ import annotations

from bisect import bisect_right
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
from typing import Annotated, Any, Literal, Mapping, Union

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from .next_open_diagnostics import NextOpenExecutionError


def _epoch(value: str) -> float:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("next-open schedule requires timezone-aware timestamps")
    return stamp.timestamp()


class ScheduledClosure(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    symbol: str = Field(pattern=r"^[A-Z0-9._-]+$")
    startTime: str
    endTime: str
    evidenceRef: str = Field(min_length=1)

    @model_validator(mode="after")
    def valid_interval(self):
        if _epoch(self.startTime) >= _epoch(self.endTime):
            raise ValueError("next-open closure must end after it starts")
        return self


class StrategyNextOpenSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schemaVersion: Literal["strategy-next-open-schedule.v1"]
    scheduleId: str = Field(min_length=1)
    startTime: str
    endTime: str
    symbols: tuple[str, ...]
    closures: tuple[ScheduledClosure, ...] = Field(max_length=20000)
    _index: dict = PrivateAttr(default_factory=dict)
    _digest: str = PrivateAttr(default="")

    @model_validator(mode="before")
    @classmethod
    def json_arrays(cls, value):
        if isinstance(value, Mapping):
            value = dict(value)
            for key in ("symbols", "closures"):
                if isinstance(value.get(key), list):
                    value[key] = tuple(value[key])
        return value

    @model_validator(mode="after")
    def valid_scope(self):
        lower, upper = _epoch(self.startTime), _epoch(self.endTime)
        if lower >= upper or not self.symbols or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("next-open schedule requires an explicit nonempty scope")
        index = {symbol: [] for symbol in self.symbols}
        for row in self.closures:
            start, end = _epoch(row.startTime), _epoch(row.endTime)
            if row.symbol not in index or not lower <= start < end <= upper:
                raise ValueError("next-open closure is outside schedule scope")
            entries = index[row.symbol]
            if entries and start <= entries[-1][1]:
                raise ValueError("next-open closures must be sorted, disjoint and nonadjacent")
            entries.append((start, end, row.evidenceRef))
        self._index.update({symbol: (tuple(row[0] for row in entries), tuple(entries))
                            for symbol, entries in index.items()})
        object.__setattr__(self, "_digest", hashlib.sha256(json.dumps(self.model_dump(mode="json"),
            sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest())
        return self

    @property
    def digest(self) -> str:
        return self._digest

    def require_window(self, symbols, start, end):
        def stamp(value):
            return _epoch(value.isoformat() if isinstance(value, datetime) else str(value))
        if (not set(symbols) <= set(self.symbols)
                or not _epoch(self.startTime) <= stamp(start) < stamp(end) <= _epoch(self.endTime)):
            raise ValueError("replay window is outside frozen next-open schedule scope")

    def bind(self, signal: Mapping[str, Any], *, created_at: Any, symbol: str) -> dict:
        from .order_lifecycle import _next_open_clock
        mode, expected = _next_open_clock(signal, created_at)
        if mode == 'next_observed_open.v1':
            raise ValueError('exact schedule cannot override an observed next-open revision')
        if expected is None:
            # A schedule does not invent an exact contract for legacy/EE
            # signals which never requested one.
            return deepcopy(dict(signal))
        if symbol not in self._index or not _epoch(self.startTime) <= expected < _epoch(self.endTime):
            raise ValueError("next-open clock is outside frozen schedule scope")
        metadata = signal.get("metadata", {})
        if "nextOpenScheduleBinding" in metadata:
            raise ValueError("next-open schedule is already bound")
        starts, intervals = self._index[symbol]
        offset = bisect_right(starts, expected) - 1
        resolved, evidence = expected, None
        if offset >= 0:
            start, end, reference = intervals[offset]
            if start <= expected < end:
                if expected != start:
                    raise NextOpenExecutionError("next-open clock is inside scheduled closure",
                        symbol=symbol, signalCreatedAt=created_at.isoformat() if isinstance(created_at, datetime) else created_at,
                        expectedOpenEpoch=expected, originalExpectedEpoch=expected,
                        scheduleId=self.scheduleId, scheduleHash=self.digest,
                        closureStart=datetime.fromtimestamp(start, tz=UTC).isoformat(),
                        closureEnd=datetime.fromtimestamp(end, tz=UTC).isoformat(),
                        evidenceRef=reference)
                resolved, evidence = end, reference
        result = deepcopy(dict(signal))
        result["metadata"]["expectedNextBarOpenEpoch"] = resolved
        result["metadata"]["nextOpenScheduleBinding"] = {
            "scheduleId": self.scheduleId, "scheduleHash": self.digest,
            "originalExpectedEpoch": expected, "resolvedExpectedEpoch": resolved,
            "evidenceRef": evidence,
        }
        return result



class StrategyNextObservedOpen(BaseModel):
    """Explicit immutable revision: wait for an observed open, never a calendar.

    Missing intervals have no execution events. The first later supplied bar is
    executed at its own timestamp/price, not at the former nominal deadline.
    This is a data-driven execution convention, not proof of exchange closure.
    """
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schemaVersion: Literal["strategy-next-observed-open.v1"]

    def require_window(self, symbols, start, end):
        # Scope remains the enclosing native request; no holiday source needed.
        if not symbols or _epoch(str(start)) >= _epoch(str(end)):
            raise ValueError("observed next-open requires a valid native window")

    def bind(self, signal: Mapping[str, Any], *, created_at: Any, symbol: str) -> dict:
        from .order_lifecycle import _next_open_clock
        result = deepcopy(dict(signal))
        metadata = result.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("observed next-open metadata must be an object")
        if "dailyExecutionClock" in metadata or "nextOpenScheduleBinding" in metadata:
            raise ValueError("observed next-open cannot override a bound calendar/daily clock")
        mode, expected = _next_open_clock(result, created_at)
        if mode == 'next_observed_open.v1':
            return result
        if expected is None:
            # An ordinary signal has no nominal future clock. Bind the
            # explicit revision anyway so source day/session admission waits
            # for the real fill. Creation is only a lower bound; the lifecycle
            # also requires a later bar index, never a fabricated next open.
            metadata['expectedNextBarOpenEpoch'] = _epoch(
                created_at.isoformat() if isinstance(created_at, datetime) else str(created_at))
        metadata['nextBarOpenContract'] = 'next_observed_open.v1'
        metadata['nextOpenRevision'] = {'from': mode or 'legacy_next_bar_open', 'to': 'next_observed_open.v1'}
        return result


# Existing exact-calendar requests keep their original model and serialization.
StrategyNextOpenPolicy = Annotated[
    Union[StrategyNextOpenSchedule, StrategyNextObservedOpen], Field(discriminator='schemaVersion')]
