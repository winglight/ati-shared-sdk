"""Exact, per-timeframe research bar coverage; never infer counts from ranges."""


from __future__ import annotations


from datetime import datetime, timedelta, timezone


import math


from typing import Any, Iterable, Mapping


from ati_shared_sdk.common.workflow_timeframes import (
    normalize_workflow_timeframe_token, workflow_timeframe_seconds,
)


from ati_shared_sdk.common.market_data.session_grid import canonical_matching_intervals, session_bar_starts

_ABSENT_INTERVALS = object()

BAR_COVERAGE_SCHEMA_VERSION = "research-bar-coverage.v1"


MAX_MISSING_BAR_RATIO = 0.005


BAR_COVERAGE_POLICY = {
    "schemaVersion": "research-bar-coverage-policy.v1",
    "maxMissingBarRatio": MAX_MISSING_BAR_RATIO,
    "denominator": "expected_session_bars",
    "missingBarAction": "skip",
}


def canonical_bar_coverage_policy(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or dict(value) != BAR_COVERAGE_POLICY:
        raise ValueError("unsupported research bar coverage policy")
    return dict(BAR_COVERAGE_POLICY)


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"bar coverage {name} must be a nonnegative integer")
    return value


def evaluate_bar_coverage(*, expected_bars: int, observed_bars: int,
                          duplicate_bars: int = 0, off_grid_bars: int = 0) -> dict[str, Any]:
    expected = _count(expected_bars, "expectedBars")
    observed = _count(observed_bars, "observedBars")
    duplicate = _count(duplicate_bars, "duplicateBars")
    off_grid = _count(off_grid_bars, "offGridBars")
    if observed > expected:
        raise ValueError("bar coverage observedBars exceeds expectedBars")
    missing = expected - observed
    return {
        "schemaVersion": BAR_COVERAGE_SCHEMA_VERSION,
        "expectedBars": expected, "observedBars": observed, "missingBars": missing,
        "duplicateBars": duplicate, "offGridBars": off_grid,
        "missingRatio": missing / expected if expected else None,
        "missingTolerance": MAX_MISSING_BAR_RATIO,
        # Integer arithmetic makes equality at 0.5% unambiguous.
        "coverageComplete": bool(expected and not duplicate and not off_grid and missing * 200 <= expected),
    }


def validate_bar_coverage(evidence: Any, *, require_admitted: bool = True) -> dict[str, Any]:
    if not isinstance(evidence, Mapping):
        raise ValueError("exact bar coverage evidence is missing")
    result = evaluate_bar_coverage(
        expected_bars=evidence.get("expectedBars"), observed_bars=evidence.get("observedBars"),
        duplicate_bars=evidence.get("duplicateBars"), off_grid_bars=evidence.get("offGridBars"),
    )
    for key in ("missingRatio", "missingTolerance"):
        supplied = evidence.get(key)
        if result[key] is not None and (isinstance(supplied, bool)
                or not isinstance(supplied, (int, float)) or not math.isfinite(supplied)):
            raise ValueError("invalid exact bar coverage ratio")
    if any(evidence.get(key) != value or (isinstance(value, (int, bool))
            and type(evidence.get(key)) is not type(value)) for key, value in result.items()):
        raise ValueError("inconsistent exact bar coverage evidence")
    if require_admitted and not result["coverageComplete"]:
        raise ValueError("requested-window missing bars exceed 0.5% or contain invalid timestamps")
    return result


def sum_bar_coverage(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Sum sessions of ONE dataset/timeframe, never different source periods."""
    counts = [validate_bar_coverage(row, require_admitted=False) for row in rows]
    return evaluate_bar_coverage(**{
        argument: sum(row[field] for row in counts)
        for argument, field in (("expected_bars", "expectedBars"), ("observed_bars", "observedBars"),
                                ("duplicate_bars", "duplicateBars"), ("off_grid_bars", "offGridBars"))
    })


def _utc(value: Any) -> datetime:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        raise ValueError("bar coverage requires valid timestamps") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("bar coverage requires timezone-aware timestamps")
    return stamp.astimezone(timezone.utc)


def timeframe_step(timeframe: str) -> timedelta:
    period = normalize_workflow_timeframe_token(timeframe)
    seconds = workflow_timeframe_seconds(period)
    if seconds is None or seconds <= 0:
        raise ValueError("unsupported exact bar coverage timeframe")
    if period != "1d" and seconds >= 86400:
        raise ValueError("exact session coverage supports intraday or 1d periods")
    return timedelta(seconds=seconds)


def missing_bar_ranges(expected: Iterable[datetime], observed: set[datetime], *,
                       step: timedelta, session_close: datetime) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for stamp in sorted(set(expected) - observed):
        end = min(stamp + step, session_close)
        text = stamp.isoformat().replace("+00:00", "Z")
        if result and result[-1]["endTime"] == text:
            result[-1]["endTime"] = end.isoformat().replace("+00:00", "Z")
            result[-1]["missingBars"] += 1
        else:
            result.append({"startTime": text, "endTime": end.isoformat().replace("+00:00", "Z"),
                           "missingBars": 1})
    return result


def validate_session_bar_coverage(evidence: Any, *, session_open: Any, session_close: Any,
                                  timeframe: str, observed_bars: int,
                                  matching_intervals: Any = _ABSENT_INTERVALS) -> dict[str, Any]:
    """Validate exact full-session counts and compact missing grid intervals."""
    result = validate_bar_coverage(evidence, require_admitted=False)
    opened, closed = _utc(session_open), _utc(session_close)
    step = timeframe_step(timeframe)
    if opened >= closed:
        raise ValueError("invalid bar coverage session bounds")
    session = {"sessionOpen": opened, "sessionClose": closed}
    if matching_intervals is not _ABSENT_INTERVALS:
        session["matchingIntervals"] = matching_intervals
    intervals = canonical_matching_intervals(session)
    expected_grid = (opened,) if timeframe == "1d" else session_bar_starts(session, step)
    expected = len(expected_grid)
    if result["expectedBars"] != expected or result["observedBars"] != _count(observed_bars, "observedBars"):
        raise ValueError("bar coverage counts do not match the session grid")
    ranges = evidence.get("missingBarRanges")
    if not isinstance(ranges, list):
        raise ValueError("bar coverage missing ranges are unavailable")
    previous_end, missing = None, 0
    for row in ranges:
        if not isinstance(row, Mapping):
            raise ValueError("invalid bar coverage missing range")
        start, end = _utc(row.get("startTime")), _utc(row.get("endTime"))
        if (not opened <= start < end <= closed or (start - opened) % step
                or (end != closed and (end - opened) % step)
                or (previous_end is not None and start <= previous_end)):
            raise ValueError("missing bar range is outside the session grid or overlaps")
        if timeframe != "1d" and not any(left <= start < end <= right for left, right in intervals):
            raise ValueError("missing bar range crosses a scheduled session matching pause")
        count = 1 if timeframe == "1d" else -(-(end - start) // step)
        if _count(row.get("missingBars"), "missingBars") != count:
            raise ValueError("missing bar range count does not match the session grid")
        previous_end, missing = end, missing + count
    if missing != result["missingBars"]:
        raise ValueError("missing bar ranges do not reconcile with coverage counts")
    return result


def _text(stamp: datetime) -> str:
    return stamp.isoformat().replace("+00:00", "Z")



