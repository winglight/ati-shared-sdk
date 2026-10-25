"""Bounded original clock evidence for one admitted, immutable source replay.

No OHLC, feature frames or provider cache. Calendar readiness is still decided
by the existing shared planner; these are previously validated source clocks.
"""

from collections import deque
from zoneinfo import ZoneInfo

from ..history_requirements import HistoryCoveragePlanner


class HistoryCoverageCheckpoint:
    def __init__(self, requirement, identity):
        self.requirement = requirement
        self.identity = identity
        self.first_clocks = []
        self.tail = deque(maxlen=max(requirement.bar_warmup, 1))
        self.buckets = [{} for _ in requirement.calendar_windows]
        self.last_time = None

    def advance(self, rows):
        stamps = [HistoryCoveragePlanner._timestamp(row) for row in rows]
        if any(a >= b for a, b in zip(stamps, stamps[1:])):
            raise ValueError("history_checkpoint_clock_order_invalid")
        for stamp in stamps:
            if self.last_time is not None and stamp <= self.last_time:
                continue
            if len(self.first_clocks) < self.requirement.bar_warmup:
                self.first_clocks.append(stamp)
            self.tail.append(stamp)
            for window, buckets in zip(self.requirement.calendar_windows, self.buckets):
                local = stamp.astimezone(ZoneInfo(window.session_timezone))
                if not window.active_at(stamp):
                    continue
                bucket = HistoryCoveragePlanner._bucket(local, window.bucket_minutes)
                sessions = buckets.setdefault(bucket, {})
                sessions.setdefault(local.date(), stamp)
                # One extra session is necessary when the target is in the
                # current session and include_current is false.
                while len(sessions) > window.sessions + 1:
                    del sessions[min(sessions)]
            self.last_time = stamp

    def prefix_rows(self):
        stamps = set(self.first_clocks) | set(self.tail)
        for buckets in self.buckets:
            for sessions in buckets.values():
                stamps.update(sessions.values())
        return [{"timestamp": stamp} for stamp in sorted(stamps)]

    def validate(
        self, rows, evaluation_start, *, identity, symbol, timeframe, require_first_evaluation=False
    ):
        from .preparation import validate_replay_history_coverage

        if self.identity != identity or self.last_time is None:
            raise ValueError("history_checkpoint_identity_changed")
        fresh = [row for row in rows if HistoryCoveragePlanner._timestamp(row) > self.last_time]
        # The source reader has validated the whole fresh interval. Old clocks
        # precede it; retain the original planner's first/any-ready policy.
        validate_replay_history_coverage(
            [*self.prefix_rows(), *fresh],
            self.requirement,
            evaluation_start,
            symbol=symbol,
            timeframe=timeframe,
            require_first_evaluation=require_first_evaluation,
        )
