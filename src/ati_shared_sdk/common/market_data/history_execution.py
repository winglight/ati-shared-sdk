"""Common causal warmup boundary for historical Backtest and Simulation replay."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.market_data.references import decode_reference_locator


HISTORY_EXECUTION_VERSION = "historical-leading-warmup.v2"


class _CausalHistoryIndex:
    """Index the planner's session/bucket counts without retaining source rows.

    This is private to one coverage query. Session first-occurrence ordinals
    prevent later observations in the supplied frame from making a prefix
    ready. Nonmonotone local dates retain the original planner path.
    """

    def __init__(self, stamps, requirement):
        self.stamps = stamps
        self.requirement = requirement
        self.windows = []
        self.monotone_dates = True
        for window in requirement.calendar_windows:
            zone = ZoneInfo(window.session_timezone)
            opened = time.fromisoformat(window.active_session_open) if window.active_session_open else None
            closed = time.fromisoformat(window.active_session_close) if window.active_session_close else None
            buckets = {}
            previous = None
            for index, stamp in enumerate(stamps):
                local = stamp.astimezone(zone)
                day = local.date()
                if previous is not None and day < previous:
                    self.monotone_dates = False
                previous = day
                if opened is not None and not opened <= local.time() <= closed:
                    continue
                bucket = HistoryCoveragePlanner._bucket(local, window.bucket_minutes)
                buckets.setdefault(bucket, {}).setdefault(day, index)
            self.windows.append((window, zone, {
                bucket: (list(sessions), list(sessions.values()))
                for bucket, sessions in buckets.items()
            }))

    def ready(self, index):
        requirement = self.requirement
        if not requirement.calendar_windows:
            return index >= requirement.bar_warmup
        for window, zone, buckets in self.windows:
            local = self.stamps[index].astimezone(zone)
            bucket = HistoryCoveragePlanner._bucket(local, window.bucket_minutes)
            dates, ordinals = buckets.get(bucket, ((), ()))
            date_end = (bisect_right(dates, local.date()) if window.include_current
                        else bisect_left(dates, local.date()))
            # Both bounds matter: an included current-session bucket may first
            # become active *after* this candidate row in a wider clock bucket.
            end = min(date_end, bisect_right(ordinals, index))
            if end < (window.minimum_comparable_sessions or window.sessions):
                return False
            if ordinals[max(0, end - window.sessions)] < requirement.bar_warmup:
                return False
        return True


def first_ready_history_index(
    rows: Sequence[Mapping[str, Any]], requirement: HistoryRequirement, start: datetime,
) -> int | None:
    """Find the earliest ready row, using only the SDK's coverage decisions.

    Readiness is monotone within a joint local-time bucket, not across buckets.
    Binary searches in those buckets avoid a quadratic per-bar planner scan.
    The SDK evaluates a candidate's prefix; later prices never establish readiness.
    """
    stamps = [HistoryCoveragePlanner._timestamp(row) for row in rows]
    if any(current <= previous for previous, current in zip(stamps, stamps[1:])):
        raise ValueError("history_coverage_invalid: timestamps must be strictly increasing")
    start = HistoryCoveragePlanner._timestamp({"timestamp": start})
    lower = bisect_left(stamps, start)
    if lower == len(rows):
        return None
    if requirement == HistoryRequirement():
        return lower
    planner = HistoryCoveragePlanner()
    frozen = tuple(rows)
    def ready(index: int) -> bool:
        return planner.evaluate(frozen[:index + 1], requirement, evaluation_index=index).ready
    # Later replay pages normally enter with a ready causal prefix. Searching
    # every local-time bucket would repeat hundreds of SDK scans on each read
    # (including ledger/ATR passes over the same Redis pages). Validate all
    # clocks above, then admit the earliest possible row with one SDK decision.
    if ready(lower):
        return lower
    coverage = _CausalHistoryIndex(stamps, requirement)
    zones = [ZoneInfo(window.session_timezone) for window in requirement.calendar_windows]
    groups: dict[tuple[int, ...], list[int]] = {}
    previous_dates = None
    monotone_dates = True
    for index, stamp in enumerate(stamps):
        local = [stamp.astimezone(zone) for zone in zones]
        dates = tuple(value.date() for value in local)
        if previous_dates is not None and any(a < b for a, b in zip(dates, previous_dates)):
            monotone_dates = False
        previous_dates = dates
        if index >= lower:
            bucket = tuple(HistoryCoveragePlanner._bucket(value, window.bucket_minutes)
                           for value, window in zip(local, requirement.calendar_windows))
            groups.setdefault(bucket, []).append(index)
    if not requirement.calendar_windows:
        candidate = max(lower, requirement.bar_warmup)
        return candidate if candidate < len(rows) and ready(candidate) else None
    if not monotone_dates or not coverage.monotone_dates:
        return next((index for index in range(lower, len(rows)) if ready(index)), None)
    earliest = None
    for indices in groups.values():
        if earliest is not None:
            indices = indices[:bisect_left(indices, earliest)]
            if not indices:
                continue
        if not coverage.ready(indices[-1]):
            continue
        lo, hi = 0, len(indices) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if coverage.ready(indices[mid]):
                hi = mid
            else:
                lo = mid + 1
        candidate = indices[lo]
        earliest = candidate if earliest is None else min(earliest, candidate)
    # Keep the original planner as the final admission authority. The index
    # accelerates candidate location; it never weakens a coverage decision.
    if earliest is not None and ready(earliest):
        return earliest
    return None


def execution_start(request: Any) -> datetime:
    """Keep the requested window immutable, including private replay chunks."""
    return _execution_start(request, _history_preparation(request))


def _history_preparation(request: Any) -> Mapping:
    locator = getattr(request, "market_data_snapshot_locator", None)
    return decode_reference_locator(locator).get("historyPreparation", {}) if locator else {}


def _execution_start(request: Any, preparation: Mapping) -> datetime:
    value = preparation.get("executionStartTime")
    if value is None:
        return request.start_time
    if preparation.get("version") != HISTORY_EXECUTION_VERSION:
        raise ValueError("history_coverage_invalid: unsupported execution boundary version")
    stamp = HistoryCoveragePlanner._timestamp({"timestamp": value})
    requested = HistoryCoveragePlanner._timestamp({"timestamp": preparation["requestedStartTime"]})
    if not requested <= stamp <= request.end_time:
        raise ValueError("history_coverage_invalid: execution boundary leaves the requested window")
    return max(request.start_time, stamp)


def execution_window(request: Any) -> dict[str, Any]:
    preparation = _history_preparation(request)
    start = _execution_start(request, preparation)
    reason = preparation.get("warmupReason")
    return {
        "startTime": start.isoformat(), "endTime": request.end_time.isoformat(),
        "requestedStartTime": request.start_time.isoformat(),
        "executionStartTime": start.isoformat(),
        "warmupSkippedInterval": ({"startTime": request.start_time.isoformat(),
                                    "endTime": start.isoformat(), "endExclusive": True}
                                   if start > request.start_time else None),
        **({"warmupReason": reason}
           if start > request.start_time and reason == "waiting_for_complete_prior_cash_session" else {}),
    }




def execution_bars(rows, *, history_context, request):
    locator = getattr(request, "market_data_snapshot_locator", None)
    preparation = decode_reference_locator(locator).get("historyPreparation", {}) if locator else {}
    return (ExecutionBars(rows, history_context=history_context)
            if preparation.get("warmupSkippedInterval") else rows)



from ati_shared_sdk.common.historical_runtime.warmup import (
    ExecutionBars as ExecutionBars,
    estimate_history_ee_atr_series as estimate_history_ee_atr_series,
)
