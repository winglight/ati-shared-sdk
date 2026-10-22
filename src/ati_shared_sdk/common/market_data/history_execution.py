"""Common causal warmup boundary for historical Backtest and Simulation replay."""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.market_data.references import decode_reference_locator


HISTORY_EXECUTION_VERSION = "historical-leading-warmup.v2"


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
    if not monotone_dates:
        return next((index for index in range(lower, len(rows)) if ready(index)), None)
    earliest = None
    for indices in groups.values():
        if earliest is not None:
            indices = indices[:bisect_left(indices, earliest)]
            if not indices:
                continue
        if not ready(indices[-1]):
            continue
        lo, hi = 0, len(indices) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if ready(indices[mid]):
                hi = mid
            else:
                lo = mid + 1
        candidate = indices[lo]
        earliest = candidate if earliest is None else min(earliest, candidate)
    return earliest


def execution_start(request: Any) -> datetime:
    """Keep the requested window immutable, including private replay chunks."""
    locator = getattr(request, "market_data_snapshot_locator", None)
    if not locator:
        return request.start_time
    preparation = decode_reference_locator(locator).get("historyPreparation", {})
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
    start = execution_start(request)
    return {
        "startTime": start.isoformat(), "endTime": request.end_time.isoformat(),
        "requestedStartTime": request.start_time.isoformat(),
        "executionStartTime": start.isoformat(),
        "warmupSkippedInterval": ({"startTime": request.start_time.isoformat(),
                                    "endTime": start.isoformat(), "endExclusive": True}
                                   if start > request.start_time else None),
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
