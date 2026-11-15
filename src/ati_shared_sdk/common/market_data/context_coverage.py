"""Native higher-context coverage and causal history, separate from scoring RTH.

Only sparse missing labels and delayed publication clocks are frozen. The
expected grid is regenerated from the independent, product-bounded calendar;
observed timestamps never define their own completeness denominator.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION, MNQ_DAILY_SOURCE_SEMANTICS, MNQ_HOURLY_SOURCE_SEMANTICS, MNQ_MINUTE_CONTEXT_SOURCE_SEMANTICS
from ati_shared_sdk.common.market_data.research_coverage import evaluate_bar_coverage, validate_bar_coverage

RESEARCH_CONTEXT_COVERAGE_VERSION = "research-context-coverage.v1"
CONTEXT_SOURCE_SEMANTICS = {
    "15m": MNQ_MINUTE_CONTEXT_SOURCE_SEMANTICS,
    "1h": MNQ_HOURLY_SOURCE_SEMANTICS,
    "1d": MNQ_DAILY_SOURCE_SEMANTICS,
}
_CONTEXT_IDENTITY = {
    "coverageRole": "HIGHER_CONTEXT", "calendar": "CME_FUTURES",
    "sessionProfile": "CME_MNQ_NATIVE_CONTEXT", "session": "NATIVE",
    "timezone": "America/Chicago",
}


def _utc(value: Any) -> datetime:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("native context requires valid timestamp evidence") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("native context requires timezone-aware timestamp evidence")
    return stamp.astimezone(UTC)


def _text(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _window(start: datetime, end: datetime) -> dict[str, str]:
    return {"startTime": _text(start), "endTime": _text(end)}


def canonical_context_source_windows(
    value: Any, *, dataset_roles: Mapping[str, str] | None,
    start: Any, end: Any,
) -> dict[str, dict[str, str]] | None:
    """Bind every context source to an explicit authorized label-read window.

    This does not infer dependency bounds or authorize truncating a scoring
    source. The caller derives context bounds from the validated graph and all
    actual consumers; this function checks the frozen representation only.
    """
    if value is None:
        return None
    if not isinstance(dataset_roles, Mapping) or not isinstance(value, Mapping):
        raise ValueError("context source windows require explicit frozen dataset roles")
    expected = {key for key, role in dataset_roles.items() if role == "HIGHER_CONTEXT"}
    if set(value) != expected:
        raise ValueError("context source windows must exactly match every higher-context dataset")
    lower, upper = _utc(start), _utc(end)
    if lower >= upper:
        raise ValueError("context source windows require a valid authorized window")
    result = {}
    for key in sorted(expected):
        bounds = value[key]
        if not isinstance(bounds, Mapping) or set(bounds) != {"startTime", "endTime"}:
            raise ValueError("context source window requires exact start and end bounds")
        own_start, own_end = _utc(bounds["startTime"]), _utc(bounds["endTime"])
        if not lower <= own_start < own_end <= upper:
            raise ValueError("context source window is outside the authorized research window")
        result[key] = _window(own_start, own_end)
    return result


def _schedule(timeframe: str, start: datetime, end: datetime) -> tuple[dict[str, str], dict[datetime, datetime]]:
    from ati_shared_sdk.common.market_data.context_calendar import expected_mnq_context_slots

    raw = expected_mnq_context_slots(timeframe, start, end)
    if (not isinstance(raw, Mapping) or not isinstance(raw.get("calendarVersion"), str)
            or not raw["calendarVersion"] or not isinstance(raw.get("evidenceHash"), str)
            or not raw["evidenceHash"] or not isinstance(raw.get("slots"), list)):
        raise ValueError("native context expected-slot calendar evidence is unavailable")
    grid = {}
    canonical = []
    previous = None
    for row in raw["slots"]:
        stamp = _utc(row.get("timestamp"))
        boundary, available = _utc(row.get("aggregationBoundary")), _utc(row.get("availableAt"))
        if (not start <= stamp < end or stamp in grid or not stamp < boundary <= available
                or (previous is not None and stamp <= previous)):
            raise ValueError("native context expected-slot calendar is inconsistent")
        previous = stamp
        grid[stamp] = available
        canonical.append({"timestamp": _text(stamp), "aggregationBoundary": _text(boundary),
                          "availableAt": _text(available)})
    return {
        "calendarVersion": raw["calendarVersion"], "calendarEvidenceHash": raw["evidenceHash"],
        "expectedSlotsHash": hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    }, grid


class ContextCoverageAccumulator:
    """Accumulate checksum-verified timing batches, without retaining OHLC."""

    def __init__(self, *, symbol: str, timeframe: str, instrument_id: str,
                 calendar_code: str, start: datetime, end: datetime,
                 source_version: str, source_manifest: str) -> None:
        if (symbol != "MNQ" or instrument_id != "future.MNQ" or calendar_code != "CME_FUTURES"
                or timeframe not in CONTEXT_SOURCE_SEMANTICS):
            raise ValueError("native higher-context coverage is unsupported for this source")
        self.start, self.end = _utc(start), _utc(end)
        if self.start >= self.end:
            raise ValueError("native context requires a valid read window")
        self.timeframe = timeframe
        self.schedule_identity, self.grid = _schedule(timeframe, self.start, self.end)
        self.identity = {**_CONTEXT_IDENTITY, "datasetKey": f"{symbol}|{timeframe}", "symbol": symbol,
                         "timeframe": timeframe, "instrumentId": instrument_id,
                         "datasetVersion": source_version, "manifestHash": source_manifest}
        self.observed: set[datetime] = set()
        self.overrides: dict[datetime, datetime] = {}
        self.duplicates, self.off_grid = 0, 0

    def add_timing_rows(self, rows: Iterable[Mapping[str, Any]]) -> None:
        for row in rows:
            stamp = _utc(row.get("timestamp"))
            if not self.start <= stamp < self.end:
                continue
            if row.get("sourceContextSemantics") != CONTEXT_SOURCE_SEMANTICS[self.timeframe]:
                raise ValueError("native context source semantics are unavailable or unsupported")
            if any(row.get(field) is False for field in ("is_closed", "isClosed", "closed")):
                raise ValueError("native context contains an explicitly unfinished bar")
            if any(row.get(field) is not None and type(row[field]) is not bool
                   for field in ("is_closed", "isClosed", "closed")):
                raise ValueError("native context contains invalid completion evidence")
            if stamp not in self.grid:
                self.off_grid += 1
                continue
            if stamp in self.observed:
                self.duplicates += 1
                continue
            nominal = self.grid[stamp]
            if self.timeframe == "15m":
                # A label alone cannot establish closure or raw-minute origin.
                # These are reserved producer fields bound to actual payloads.
                if (not any(row.get(field) is True for field in ("is_closed", "isClosed", "closed"))
                        or _utc(row.get("aggregationBoundary")) != nominal
                        or row.get("availableAt") is None or _utc(row["availableAt"]) < nominal
                        or (row.get("end") is not None and _utc(row["end"]) != nominal)):
                    raise ValueError("native minute context completion provenance is unavailable")
            clocks = [nominal]
            for field in ("end", "availableAt", "available_at"):
                if row.get(field) is not None:
                    value = _utc(row[field])
                    if field == "end" and value <= stamp:
                        raise ValueError("native context end must follow its source label")
                    clocks.append(value)
            if self.timeframe == "1d":
                from ati_shared_sdk.common.market_data.source_constants import DAILY_AVAILABILITY_DERIVATION, DATABENTO_DAILY_POLICY
                if (not any(row.get(field) is True for field in ("is_closed", "isClosed", "closed"))
                        or row.get("availabilityDerivation") != DAILY_AVAILABILITY_DERIVATION
                        or row.get("sourceDailyPolicy") != DATABENTO_DAILY_POLICY
                        or row.get("barTimeSemantics") != "trade_date_label"
                        or _utc(row.get("aggregationBoundary")) != nominal
                        or row.get("availableAt") is None):
                    raise ValueError("native daily context completion provenance is unavailable")
            available = max(clocks)
            self.observed.add(stamp)
            if available > nominal:
                self.overrides[stamp] = available

    def finalize(self) -> dict[str, Any]:
        return {
            **self.identity,
            **evaluate_bar_coverage(expected_bars=len(self.grid), observed_bars=len(self.observed),
                                    duplicate_bars=self.duplicates, off_grid_bars=self.off_grid),
            "window": _window(self.start, self.end), "sessions": [], "scopeBasis": "SOURCE_LABELS",
            "contextProof": {
                "schemaVersion": RESEARCH_CONTEXT_COVERAGE_VERSION, **self.schedule_identity,
                "readSemanticsVersion": BAR_READ_SEMANTICS_VERSION,
                "sourceSemantics": CONTEXT_SOURCE_SEMANTICS[self.timeframe],
                "readWindow": _window(self.start, self.end),
                "missingBarTimestamps": [_text(stamp) for stamp in sorted(self.grid.keys() - self.observed)],
                "availabilityOverrides": [{"timestamp": _text(stamp), "availableAt": _text(available)}
                                          for stamp, available in sorted(self.overrides.items())],
            },
        }


def _checked_proof(evidence: Any) -> tuple[dict[datetime, datetime], set[datetime], dict[datetime, datetime]]:
    if not isinstance(evidence, Mapping):
        raise ValueError("native context coverage evidence is missing")
    timeframe = evidence.get("timeframe")
    if (timeframe not in CONTEXT_SOURCE_SEMANTICS or evidence.get("symbol") != "MNQ"
            or evidence.get("instrumentId") != "future.MNQ"
            or evidence.get("datasetKey") != f"MNQ|{timeframe}"
            or any(evidence.get(key) != value for key, value in _CONTEXT_IDENTITY.items())
            or evidence.get("sessions") != []):
        raise ValueError("native context coverage identity is unavailable or inconsistent")
    proof = evidence.get("contextProof")
    if (not isinstance(proof, Mapping) or proof.get("schemaVersion") != RESEARCH_CONTEXT_COVERAGE_VERSION
            or proof.get("readSemanticsVersion") != BAR_READ_SEMANTICS_VERSION
            or proof.get("sourceSemantics") != CONTEXT_SOURCE_SEMANTICS[timeframe]
            or not isinstance(proof.get("readWindow"), Mapping)):
        raise ValueError("native context coverage semantics are unavailable or inconsistent")
    lower, upper = _utc(proof["readWindow"].get("startTime")), _utc(proof["readWindow"].get("endTime"))
    if lower >= upper:
        raise ValueError("native context read window is invalid")
    identity, grid = _schedule(timeframe, lower, upper)
    if any(proof.get(key) != value for key, value in identity.items()):
        raise ValueError("native context expected-slot calendar identity changed")
    raw_missing = proof.get("missingBarTimestamps")
    if not isinstance(raw_missing, list):
        raise ValueError("native context missing-label evidence is unavailable")
    missing_list = [_utc(value) for value in raw_missing]
    missing = set(missing_list)
    if missing_list != sorted(missing) or not missing.issubset(grid):
        raise ValueError("native context missing labels do not match the expected grid")
    raw_overrides = proof.get("availabilityOverrides")
    if not isinstance(raw_overrides, list):
        raise ValueError("native context actual timing evidence is unavailable")
    overrides = {}
    previous = None
    for row in raw_overrides:
        if not isinstance(row, Mapping) or set(row) != {"timestamp", "availableAt"}:
            raise ValueError("native context availability override is invalid")
        stamp, available = _utc(row["timestamp"]), _utc(row["availableAt"])
        if (stamp not in grid or stamp in missing or available <= grid[stamp]
                or (previous is not None and stamp <= previous)):
            raise ValueError("native context availability override does not match the observed grid")
        previous = stamp
        overrides[stamp] = available
    return grid, missing, overrides


def _prefix_count(grid: Mapping[datetime, datetime], missing: set[datetime],
                  overrides: Mapping[datetime, datetime], *, as_of: datetime,
                  lower_bound: datetime) -> int:
    count, prefix = 0, None
    for stamp, nominal in grid.items():
        if stamp >= as_of:
            break
        if stamp in missing:
            continue
        available = overrides.get(stamp, nominal)
        prefix = max(prefix, available) if prefix is not None else available
        if prefix > as_of:
            break
        if stamp >= lower_bound:
            count += 1
    return count


def _scope_counts(grid: Mapping[datetime, datetime], missing: set[datetime],
                  overrides: Mapping[datetime, datetime], *, start: datetime, end: datetime,
                  basis: str) -> dict[str, Any]:
    if basis == "SOURCE_LABELS":
        expected = {stamp for stamp in grid if start <= stamp < end}
        return evaluate_bar_coverage(expected_bars=len(expected), observed_bars=len(expected - missing))
    if basis != "NOMINAL_AVAILABILITY":
        raise ValueError("native context coverage scope basis is unavailable")
    expected = {stamp for stamp, available in grid.items() if start < available <= end}
    observed, prefix = 0, None
    for stamp, nominal in grid.items():
        if stamp in missing:
            continue
        available = overrides.get(stamp, nominal)
        prefix = max(prefix, available) if prefix is not None else available
        if stamp in expected and prefix <= end:
            observed += 1
    return evaluate_bar_coverage(expected_bars=len(expected), observed_bars=observed)


def _validated_scope(evidence: Any) -> tuple[dict[datetime, datetime], set[datetime], dict[datetime, datetime], datetime, datetime]:
    total = validate_bar_coverage(evidence, require_admitted=False)
    if total["duplicateBars"] or total["offGridBars"]:
        raise ValueError("native context coverage contains duplicate or off-grid timestamps")
    grid, missing, overrides = _checked_proof(evidence)
    source_window = evidence.get("window")
    if not isinstance(source_window, Mapping):
        raise ValueError("native context coverage window is missing")
    lower, upper = _utc(source_window.get("startTime")), _utc(source_window.get("endTime"))
    read_window = evidence["contextProof"]["readWindow"]
    if not _utc(read_window["startTime"]) <= lower < upper <= _utc(read_window["endTime"]):
        raise ValueError("native context window is outside its frozen read window")
    if _scope_counts(grid, missing, overrides, start=lower, end=upper, basis=evidence.get("scopeBasis")) != total:
        raise ValueError("native context counts do not reconcile with the independent expected grid")
    return grid, missing, overrides, lower, upper


def slice_context_bar_coverage(evidence: Any, *, start: Any, end: Any) -> dict[str, Any]:
    """Recount scoring by nominal publication in (start, end], retaining clocks.

    Source reads use label-based half-open bounds. A scoring phase uses the
    independently known nominal completion clock so a daily midnight label is
    not silently omitted when its first scoring session starts that afternoon.
    Actual later availability remains a prefix barrier and cannot become an
    observed phase bar before the phase finishes.
    """
    grid, missing, overrides, lower, upper = _validated_scope(evidence)
    start, end = _utc(start), _utc(end)
    if not lower <= start < end <= upper:
        raise ValueError("requested context coverage window is outside the frozen source window")
    return {**dict(evidence),
            **_scope_counts(grid, missing, overrides, start=start, end=end, basis="NOMINAL_AVAILABILITY"),
            "window": _window(start, end), "scopeBasis": "NOMINAL_AVAILABILITY"}


def validate_context_bar_coverage(evidence: Any, *, start: Any, end: Any,
                                  require_admitted: bool = True) -> dict[str, Any]:
    grid, missing, overrides, lower, upper = _validated_scope(evidence)
    if (lower, upper) != (_utc(start), _utc(end)):
        raise ValueError("native context coverage must match the actual requested window")
    if require_admitted:
        # A phase never borrows completeness from a broad warmup denominator.
        # The original read itself must also have certified source coverage.
        validate_bar_coverage(evaluate_bar_coverage(expected_bars=len(grid), observed_bars=len(grid) - len(missing)))
        if evidence["expectedBars"] == 0 and evidence["scopeBasis"] == "NOMINAL_AVAILABILITY":
            read_lower = _utc(evidence["contextProof"]["readWindow"]["startTime"])
            if not _prefix_count(grid, missing, overrides, as_of=lower, lower_bound=read_lower):
                raise ValueError("empty native context phase has no available history prefix")
        else:
            validate_bar_coverage(evidence)
    return dict(evidence)


def rescope_context_bar_coverage(evidence: Any, *, start: Any, end: Any) -> dict[str, Any]:
    """Recount a rerun inside the same certified source read, without new data.

    Unlike an ordinary phase slice, the score window may move outside the old
    score phase. The immutable contextProof still certifies every source label,
    missing label and availability clock in its original readWindow.
    """
    grid, missing, overrides, lower, upper = _validated_scope(evidence)
    validate_context_bar_coverage(evidence, start=lower, end=upper)
    start, end = _utc(start), _utc(end)
    frozen = evidence["contextProof"]["readWindow"]
    if not _utc(frozen["startTime"]) <= start < end <= _utc(frozen["endTime"]):
        raise ValueError("requested context coverage window is outside the frozen source read window")
    result = {**dict(evidence),
              **_scope_counts(grid, missing, overrides, start=start, end=end, basis="NOMINAL_AVAILABILITY"),
              "window": _window(start, end), "scopeBasis": "NOMINAL_AVAILABILITY"}
    return validate_context_bar_coverage(result, start=start, end=end)


def context_available_prefix_count(evidence: Any, *, as_of: Any, lower_bound: Any = None) -> int:
    """Count closed observed history whose complete source prefix is available.

    ``lower_bound`` limits counted history, but never erases earlier prefix
    delays in the certified read. Missing bars are skipped, matching the frozen
    missing-bar policy; they never create fictitious indicator history.
    """
    from .observed_coverage import is_observed, prefix_count
    if is_observed(evidence):
        return prefix_count(evidence, as_of=as_of, lower_bound=lower_bound)
    grid, missing, overrides, _, _ = _validated_scope(evidence)
    as_of = _utc(as_of)
    read_window = evidence["contextProof"]["readWindow"]
    lower, upper = _utc(read_window["startTime"]), _utc(read_window["endTime"])
    count_lower = _utc(lower_bound) if lower_bound is not None else lower
    if not lower <= count_lower <= as_of <= upper:
        raise ValueError("native context warmup cutoff is outside the certified read window")
    return _prefix_count(grid, missing, overrides, as_of=as_of, lower_bound=count_lower)
