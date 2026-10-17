"""Exact, per-timeframe research bar coverage; never infer counts from ranges."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Any, Iterable, Mapping

from ati_shared_sdk.common.workflow_timeframes import (
    normalize_workflow_timeframe_token, workflow_timeframe_seconds,
)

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
                                  timeframe: str, observed_bars: int) -> dict[str, Any]:
    """Validate exact full-session counts and compact missing grid intervals."""
    result = validate_bar_coverage(evidence, require_admitted=False)
    opened, closed = _utc(session_open), _utc(session_close)
    step = timeframe_step(timeframe)
    if opened >= closed:
        raise ValueError("invalid bar coverage session bounds")
    expected = 1 if timeframe == "1d" else -(-(closed - opened) // step)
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
        count = 1 if timeframe == "1d" else -(-(end - start) // step)
        if _count(row.get("missingBars"), "missingBars") != count:
            raise ValueError("missing bar range count does not match the session grid")
        previous_end, missing = end, missing + count
    if missing != result["missingBars"]:
        raise ValueError("missing bar ranges do not reconcile with coverage counts")
    return result


def _text(stamp: datetime) -> str:
    return stamp.isoformat().replace("+00:00", "Z")


def slice_bar_coverage(evidence: Any, *, start: Any, end: Any) -> dict[str, Any]:
    """Recount a contained phase from certified missing labels, without OHLC reads.

    The frozen source's full window and all rows are revalidated before clipping;
    counts from other phases, sessions or timeframes can never dilute a deficit.
    """
    if isinstance(evidence, Mapping) and evidence.get("coverageRole") == "HIGHER_CONTEXT":
        from cloud_common.research_context_coverage import slice_context_bar_coverage

        return slice_context_bar_coverage(evidence, start=start, end=end)
    total = validate_bar_coverage(evidence, require_admitted=False)
    if total["duplicateBars"] or total["offGridBars"]:
        raise ValueError("source bar coverage contains invalid timestamps")
    source_window = evidence.get("window")
    if not isinstance(source_window, Mapping):
        raise ValueError("source bar coverage window is missing")
    lower, upper = _utc(source_window.get("startTime")), _utc(source_window.get("endTime"))
    start, end = _utc(start), _utc(end)
    if not lower <= start < end <= upper:
        raise ValueError("requested bar coverage window is outside the frozen source window")
    symbol, timeframe = evidence.get("symbol"), evidence.get("timeframe")
    if (not isinstance(symbol, str) or not symbol or symbol != symbol.strip().upper()
            or not isinstance(timeframe, str) or timeframe != timeframe.removeprefix("bar_")
            or evidence.get("datasetKey") != f"{symbol}|{timeframe}"
            or not str(evidence.get("instrumentId") or "").endswith("." + symbol)
            or not evidence.get("datasetVersion") or not evidence.get("manifestHash")):
        raise ValueError("source bar coverage dataset identity is missing or inconsistent")
    step = timeframe_step(timeframe)
    rows = evidence.get("sessions")
    if not isinstance(rows, list) or not rows:
        raise ValueError("source bar coverage sessions are missing")
    checked, selected = [], []
    previous_close = None
    dates: set[str] = set()
    for row in rows:
        counts = validate_bar_coverage(row, require_admitted=False)
        opened, closed = _utc(row.get("sessionOpen")), _utc(row.get("sessionClose"))
        query_start, query_end = _utc(row.get("startTime")), _utc(row.get("endTime"))
        label = row.get("date")
        if (not isinstance(label, str) or label in dates or label != opened.date().isoformat()
                or not query_start <= opened < closed == query_end
                or closed - query_start > timedelta(days=2)
                or (previous_close is not None and opened < previous_close)):
            raise ValueError("invalid source bar coverage session calendar")
        dates.add(label)
        previous_close = closed
        full_grid = ({query_start} if timeframe == "1d" else
                     {opened + index * step for index in range(-(-(closed - opened) // step))})
        expected = {stamp for stamp in full_grid if lower <= stamp < upper}
        if not expected or len(expected) != counts["expectedBars"]:
            raise ValueError("source expected bars do not match the requested session grid")
        ranges = row.get("missingBarRanges")
        if not isinstance(ranges, list):
            raise ValueError("source missing bar ranges are unavailable")
        missing: set[datetime] = set()
        previous_end = None
        for item in ranges:
            if not isinstance(item, Mapping):
                raise ValueError("invalid source missing bar range")
            range_start, range_end = _utc(item.get("startTime")), _utc(item.get("endTime"))
            candidates = {stamp for stamp in expected if range_start <= stamp < range_end}
            if (not candidates or min(candidates) != range_start
                    or range_end != min(max(candidates) + step, closed)
                    or (previous_end is not None and range_start <= previous_end)
                    or _count(item.get("missingBars"), "missingBars") != len(candidates)):
                raise ValueError("source missing range does not match the requested session grid")
            missing.update(candidates)
            previous_end = range_end
        if len(missing) != counts["missingBars"]:
            raise ValueError("source missing ranges do not reconcile with exact counts")
        checked.append(counts)
        clipped = {stamp for stamp in expected if start <= stamp < end}
        if clipped:
            observed = clipped - missing
            selected.append({
                "date": label, "startTime": _text(query_start), "endTime": _text(query_end),
                "sessionOpen": _text(opened), "sessionClose": _text(closed),
                **evaluate_bar_coverage(expected_bars=len(clipped), observed_bars=len(observed)),
                "missingBarRanges": missing_bar_ranges(clipped, observed, step=step, session_close=closed),
            })
    if sum_bar_coverage(checked) != total:
        raise ValueError("source session counts do not reconcile with requested-window totals")
    return {**dict(evidence), **sum_bar_coverage(selected),
            "window": {"startTime": _text(start), "endTime": _text(end)}, "sessions": selected}


def validate_source_bar_coverage(
    value: Any, *, policy: Any, start: Any, end: Any,
    source_windows: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    canonical_bar_coverage_policy(policy)
    if not isinstance(value, list) or not value:
        raise ValueError("exact source bar coverage evidence is missing")
    if source_windows is not None:
        contexts = {row.get("datasetKey") for row in value
                    if isinstance(row, Mapping) and row.get("coverageRole") == "HIGHER_CONTEXT"}
        if not isinstance(source_windows, Mapping) or set(source_windows) != contexts:
            raise ValueError("frozen context source windows must match every higher-context dataset")
    result, keys = [], set()
    for evidence in value:
        if not isinstance(evidence, Mapping) or not isinstance(evidence.get("window"), Mapping):
            raise ValueError("source bar coverage window is missing")
        own_start, own_end = start, end
        if source_windows is not None and evidence.get("coverageRole") == "HIGHER_CONTEXT":
            frozen = source_windows.get(evidence.get("datasetKey"))
            if not isinstance(frozen, Mapping) or set(frozen) != {"startTime", "endTime"}:
                raise ValueError("frozen context source window is malformed")
            floor, ceiling = _utc(frozen["startTime"]), _utc(frozen["endTime"])
            read_window = (evidence.get("contextProof") or {}).get("readWindow")
            if (not isinstance(read_window, Mapping) or floor >= ceiling
                    or _utc(read_window.get("startTime")) != floor
                    or _utc(read_window.get("endTime")) != ceiling):
                raise ValueError("context coverage read window differs from the frozen source window")
            if evidence.get("scopeBasis") == "SOURCE_LABELS":
                if not _utc(start) <= floor < ceiling <= _utc(end):
                    raise ValueError("context source window leaves the authorized data scope")
                own_start, own_end = floor, ceiling
            elif not floor <= _utc(start) < _utc(end) <= ceiling:
                raise ValueError("context scoring phase leaves the frozen source window")
        if (_utc(evidence["window"].get("startTime")) != _utc(own_start)
                or _utc(evidence["window"].get("endTime")) != _utc(own_end)):
            raise ValueError("source bar coverage must match the actual requested window")
        if evidence.get("coverageRole") == "HIGHER_CONTEXT":
            from cloud_common.research_context_coverage import validate_context_bar_coverage

            normalized = validate_context_bar_coverage(evidence, start=own_start, end=own_end)
        else:
            normalized = slice_bar_coverage(evidence, start=start, end=end)
            validate_bar_coverage(normalized)
        key = normalized["datasetKey"]
        if key in keys:
            raise ValueError("duplicate source bar coverage dataset")
        keys.add(key)
        result.append(normalized)
    return result

