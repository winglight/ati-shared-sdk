"""Cloud-specific source/context coverage adapters over the shared pure core.

Native higher-context calendar and storage validation remain in Cloud. Shared
session consumers never import or bypass those Cloud-specific branches.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any, Mapping
from ati_shared_sdk.common.market_data.session_grid import (
    SessionBarGrid, session_bar_grid, session_bar_starts as session_bar_starts,
)
from ati_shared_sdk.common.historical_runtime.bar_coverage import (
    BAR_COVERAGE_SCHEMA_VERSION as BAR_COVERAGE_SCHEMA_VERSION,
    MAX_MISSING_BAR_RATIO as MAX_MISSING_BAR_RATIO,
    BAR_COVERAGE_POLICY as BAR_COVERAGE_POLICY,
    canonical_bar_coverage_policy as canonical_bar_coverage_policy,
    _count as _count,
    evaluate_bar_coverage as evaluate_bar_coverage,
    validate_bar_coverage as validate_bar_coverage,
    sum_bar_coverage as sum_bar_coverage,
    _utc as _utc,
    timeframe_step as timeframe_step,
    missing_bar_ranges as missing_bar_ranges,
    validate_session_bar_coverage as validate_session_bar_coverage,
    _text as _text,
)


def _eth_source_sessions(
    evidence: Mapping[str, Any], lower: datetime, upper: datetime, step: timedelta,
) -> dict[str, Mapping[str, Any]]:
    """Independently bind overnight labels and boundaries to the audited calendar."""
    from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule

    profile = exact_session_profile(
        evidence.get("calendar"), evidence.get("session"),
        evidence.get("instrumentId"), evidence.get("timeframe"),
    )
    if (not profile.bounded_schedule or evidence.get("session") != "ETH"
            or evidence.get("sessionProfile") != profile.name
            or evidence.get("timezone") != profile.timezone):
        raise ValueError("source ETH bar coverage session identity is inconsistent")
    canonical = exact_session_schedule(profile, evidence["instrumentId"], lower, upper)
    if any(evidence.get(key) != value for key, value in canonical["identity"].items()):
        raise ValueError("source ETH bar coverage calendar evidence is inconsistent")
    result = {}
    for row in canonical["sessions"]:
        opened, closed = _utc(row["sessionOpen"]), _utc(row["sessionClose"])
        # Paused envelopes remain visible even when a window has zero labels.
        if (session_bar_grid(row, step, start=lower, end=upper).count
                or (len(row.get("matchingIntervals", [])) > 1 and opened < upper and closed > lower)):
            result[row["date"]] = row
    return result


def _validate_eth_session(row: Mapping[str, Any], canonical: Mapping[str, Any] | None) -> None:
    if canonical is None or any(
        _utc(row.get(key)) != _utc(canonical[key])
        for key in ("startTime", "endTime", "sessionOpen", "sessionClose")
    ):
        raise ValueError("source ETH bar coverage session differs from the canonical calendar")
    intervals = row.get("matchingIntervals")
    expected = canonical["matchingIntervals"]
    if (not isinstance(intervals, list) or len(intervals) != len(expected)
            or any(not isinstance(item, Mapping)
                   or _utc(item.get("startTime")) != _utc(reference["startTime"])
                   or _utc(item.get("endTime")) != _utc(reference["endTime"])
                   for item, reference in zip(intervals, expected))):
        raise ValueError("source ETH bar coverage matching intervals differ from the canonical calendar")


def slice_bar_coverage(evidence: Any, *, start: Any, end: Any) -> dict[str, Any]:
    """Recount a contained phase from certified missing labels, without OHLC reads.

    The frozen source's full window and all rows are revalidated before clipping;
    counts from other phases, sessions or timeframes can never dilute a deficit.
    """
    from .observed_coverage import is_observed, normalize
    if is_observed(evidence):
        return normalize(evidence, start=start, end=end)
    if isinstance(evidence, Mapping) and evidence.get("coverageRole") == "HIGHER_CONTEXT":
        from ati_shared_sdk.common.market_data.context_coverage import slice_context_bar_coverage

        return slice_context_bar_coverage(evidence, start=start, end=end)
    total = validate_bar_coverage(evidence, require_admitted=False)
    if total["duplicateBars"] or total["offGridBars"]:
        from ati_shared_sdk.common.market_data.coverage_diagnostics import CoverageAdmissionError
        raise CoverageAdmissionError([evidence])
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
            or not str(evidence.get("instrumentId") or "").endswith("." + symbol)):
        raise ValueError("source bar coverage dataset identity is missing or inconsistent")
    step = timeframe_step(timeframe)
    eth_sessions = (
        _eth_source_sessions(evidence, lower, upper, step)
        if evidence.get("session") == "ETH" or evidence.get("sessionProfile") == "CME_EQUITY_GLOBEX_ETH"
        else None
    )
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
        if (not isinstance(label, str) or label in dates
                or (eth_sessions is None and label != opened.date().isoformat())
                or not query_start <= opened < closed == query_end
                or closed - query_start > timedelta(days=2)
                or (previous_close is not None and opened < previous_close)):
            raise ValueError("invalid source bar coverage session calendar")
        if eth_sessions is not None:
            _validate_eth_session(row, eth_sessions.get(label))
        dates.add(label)
        previous_close = closed
        full_grid = (SessionBarGrid(step, ((query_start, 1, 0),), 1) if timeframe == "1d" else
                     session_bar_grid(row, step))
        expected = full_grid.clipped(start=lower, end=upper)
        paused_overlap = bool(eth_sessions is not None and len(row.get("matchingIntervals", [])) > 1
                              and opened < upper and closed > lower)
        if (not expected.count and not paused_overlap) or expected.count != counts["expectedBars"]:
            raise ValueError("source expected bars do not match the requested session grid")
        ranges = row.get("missingBarRanges")
        if not isinstance(ranges, list):
            raise ValueError("source missing bar ranges are unavailable")
        missing = 0
        missing_grids = []
        previous_end = None
        for item in ranges:
            if not isinstance(item, Mapping):
                raise ValueError("invalid source missing bar range")
            range_start, range_end = _utc(item.get("startTime")), _utc(item.get("endTime"))
            candidates = expected.clipped(start=range_start, end=range_end)
            first = candidates.segments[0][0] if candidates.count else None
            last = (candidates.segments[-1][0] + (candidates.segments[-1][1] - 1) * step
                    if candidates.count else None)
            if (not candidates.count or first != range_start
                    or last - first != (candidates.count - 1) * step
                    or range_end != min(last + step, closed)
                    or (previous_end is not None and range_start <= previous_end)
                    or _count(item.get("missingBars"), "missingBars") != candidates.count):
                raise ValueError("source missing range does not match the requested session grid")
            missing += candidates.count
            missing_grids.append(candidates)
            previous_end = range_end
        if missing != counts["missingBars"]:
            raise ValueError("source missing ranges do not reconcile with exact counts")
        checked.append(counts)
        clipped = expected.clipped(start=start, end=end)
        if clipped.count or (paused_overlap and opened < end and closed > start):
            lost_ranges = []
            for grid in missing_grids:
                lost = grid.clipped(start=start, end=end)
                if lost.count:
                    first = lost.segments[0][0]
                    last = lost.segments[-1][0] + (lost.segments[-1][1] - 1) * step
                    lost_ranges.append({"startTime": _text(first), "endTime": _text(min(last + step, closed)),
                                        "missingBars": lost.count})
            observed = clipped.count - sum(item["missingBars"] for item in lost_ranges)
            selected.append({
                "date": label, "startTime": _text(query_start), "endTime": _text(query_end),
                "sessionOpen": _text(opened), "sessionClose": _text(closed),
                **({"matchingIntervals": [{"startTime": _text(_utc(item["startTime"])),
                                            "endTime": _text(_utc(item["endTime"]))}
                                           for item in eth_sessions[label]["matchingIntervals"]]}
                   if eth_sessions is not None else {}),
                **evaluate_bar_coverage(expected_bars=clipped.count, observed_bars=observed),
                "missingBarRanges": lost_ranges,
            })
    if eth_sessions is not None and dates != set(eth_sessions):
        raise ValueError("source ETH bar coverage sessions do not cover the canonical calendar")
    if sum_bar_coverage(checked) != total:
        raise ValueError("source session counts do not reconcile with requested-window totals")
    return {**dict(evidence), **sum_bar_coverage(selected),
            "window": {"startTime": _text(start), "endTime": _text(end)}, "sessions": selected}


def validate_source_bar_coverage(
    value: Any, *, policy: Any, start: Any, end: Any,
    source_windows: Mapping[str, Mapping[str, Any]] | None = None,
    allow_missing_bars: bool = False,
    observed_only: bool = False,
) -> list[dict[str, Any]]:
    canonical_bar_coverage_policy(policy)
    if observed_only:
        from .observed_coverage import normalize
        if not isinstance(value, list) or not value:
            raise ValueError("research coverage dataset scope is missing")
        result = []
        keys = set()
        for row in value:
            own_start, own_end = start, end
            if isinstance(row, Mapping) and row.get('coverageRole') == 'HIGHER_CONTEXT' and source_windows is not None:
                frozen = source_windows.get(row.get('datasetKey'))
                if not isinstance(frozen, Mapping):
                    raise ValueError('context source read window is missing')
                own_start, own_end = row['window']['startTime'], row['window']['endTime']
                if not _utc(frozen['startTime']) <= _utc(own_start) < _utc(own_end) <= min(_utc(end), _utc(frozen['endTime'])):
                    raise ValueError('context source window leaves authorized scope')
            normalized = normalize(row, start=own_start, end=own_end)
            if normalized['datasetKey'] in keys:
                raise ValueError('duplicate research coverage dataset')
            keys.add(normalized['datasetKey']); result.append(normalized)
        return result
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
        from .observed_coverage import is_observed, normalize
        if is_observed(evidence):
            normalized = normalize(evidence, start=own_start, end=own_end)
        elif evidence.get("coverageRole") == "HIGHER_CONTEXT":
            from ati_shared_sdk.common.market_data.context_coverage import validate_context_bar_coverage

            normalized = validate_context_bar_coverage(evidence, start=own_start, end=own_end)
        else:
            normalized = slice_bar_coverage(evidence, start=start, end=end)
            if not normalized["coverageComplete"]:
                # The grid/counts are already validated. Preserve their existing
                # safe diagnostics before the pure SDK admission error drops
                # them; no new source scan or different tolerance is needed.
                from ati_shared_sdk.common.market_data.coverage_diagnostics import CoverageAdmissionError
                failure = CoverageAdmissionError([normalized])
                if failure.diagnostics:
                    raise failure
                # Legacy minimal evidence has no source provenance to project;
                # retain its original SDK rejection instead of inventing it.
            # Only admission changes. slice_bar_coverage already rejects
            # duplicates/off-grid labels and validates every range and count.
            # Keep the original coverageComplete/tolerance/counts as evidence.
            validate_bar_coverage(normalized)
        key = normalized["datasetKey"]
        if key in keys:
            raise ValueError("duplicate source bar coverage dataset")
        keys.add(key)
        result.append(normalized)
    return result
