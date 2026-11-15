"""Bounded, source-owned coverage diagnostics without private transport data."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ati_shared_sdk.common.historical_runtime.bar_coverage import validate_bar_coverage

RESEARCH_COVERAGE_PLANNING_VERSION = "research-preflight-scoped-calendar.v1"


def coverage_diagnostics(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for source in rows:
        from ati_shared_sdk.common.market_data.observed_coverage import is_observed, normalize
        if is_observed(source):
            window = source.get('window') or {}
            checked = normalize(source, start=window.get('startTime'), end=window.get('endTime'))
            # Diagnostics describe actual observations only, without leaking
            # transport keys, context rows or claiming a theoretical deficit.
            result.append({
                **{key:checked[key] for key in ('schemaVersion','coverageBasis','observationStatus',
                    'datasetKey','symbol','timeframe','window','observedBars','expectedBars',
                    'missingBars','missingRatio','coverageComplete')},
                'denominator':'UNKNOWN', 'receivedBars':checked.get('observedBars'),
                **{key:checked[key] for key in ('firstBarTime','lastBarTime','observationManifestHash',
                    'datasetVersion','manifestHash','instrumentId') if isinstance(checked.get(key),str)},
            })
            continue
        counts = validate_bar_coverage(source, require_admitted=False)
        affected = [row for row in source.get("sessions", [])
                    if row.get("missingBars") or row.get("duplicateBars") or row.get("offGridBars")]
        days = []
        for row in affected[:100]:
            ranges = row.get("missingBarRanges", [])
            days.append({
                **{key: row[key] for key in ("date", "sessionOpen", "sessionClose")},
                **validate_bar_coverage(row, require_admitted=False),
                "missingBarRanges": [{key: item[key] for key in ("startTime", "endTime", "missingBars")}
                                     for item in ranges[:20]],
                "omittedMissingRangeCount": max(0, len(ranges) - 20),
            })
        result.append({
            **{key: source[key] for key in ("datasetKey", "symbol", "timeframe", "instrumentId",
                "calendar", "sessionProfile", "session", "timezone")},
            # Catalog labels are optional observations, never diagnostic admission gates.
            **{key: source[key] for key in ("datasetVersion", "manifestHash")
               if isinstance(source.get(key), str)},
            "window": {key: source["window"][key] for key in ("startTime", "endTime")},
            **counts,
            "receivedBars": counts["observedBars"] + counts["duplicateBars"] + counts["offGridBars"],
            "denominator": "expected_session_bars",
            "affectedSessionCount": len(affected), "affectedSessions": days,
            "omittedAffectedSessionCount": max(0, len(affected) - 100),
        })
    return result


class CoverageAdmissionError(ValueError):
    """A verified grid failed the frozen quality policy; counts are inspectable."""

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        try:
            self.diagnostics = coverage_diagnostics(rows)
        except (KeyError, TypeError, ValueError):
            # Malformed legacy evidence cannot claim a certified source.
            self.diagnostics = []
        if not self.diagnostics:
            super().__init__("source bar coverage contains invalid timestamps or lacks diagnostic provenance")
            return
        if any(row.get('coverageBasis') == 'OBSERVED_TIMESTAMPS' for row in self.diagnostics):
            super().__init__('observed source coverage has no theoretical completeness denominator')
            return
        failed = next((row for row in self.diagnostics if not row["coverageComplete"]), self.diagnostics[0])
        super().__init__(
            "requested-window missing bars exceed 0.5% or contain invalid timestamps; "
            f"dataset={failed['datasetKey']}; expected={failed['expectedBars']}; "
            f"observed={failed['observedBars']}; missing={failed['missingBars']}; "
            f"duplicate={failed['duplicateBars']}; offGrid={failed['offGridBars']}"
        )
