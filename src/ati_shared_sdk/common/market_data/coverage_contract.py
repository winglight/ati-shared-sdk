"""Bind exact source-bar quality to frozen research windows and identities."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from ati_shared_sdk.common.workflow_timeframes import workflow_timeframe_seconds

from ati_shared_sdk.common.market_data.research_coverage import canonical_bar_coverage_policy, slice_bar_coverage, timeframe_step, validate_source_bar_coverage

from ati_shared_sdk.common.market_data.source_identity import canonical_source_identity, source_identity_from_coverage


def coverage_policy(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    return (canonical_bar_coverage_policy(snapshot['barCoveragePolicy'])
            if 'barCoveragePolicy' in snapshot else None)


def validate_coverage_roles(
    rows: list[Mapping[str, Any]], roles: Any, *, primary_timeframe: Any = None,
) -> dict[str, str] | None:
    """A row cannot opt itself out of primary/distribution session checks."""
    if roles is None:
        if any(row.get("coverageRole") is not None for row in rows):
            raise ValueError("source coverage roles require the frozen dataset role binding")
        return None
    keys = {row.get("datasetKey") for row in rows}
    if (not isinstance(roles, Mapping) or set(roles) != keys
            or any(not isinstance(role, str) or role not in {"PRIMARY", "LOWER_DISTRIBUTION", "HIGHER_CONTEXT"}
                   for role in roles.values())):
        raise ValueError("source coverage roles must match every frozen dataset")
    seconds = workflow_timeframe_seconds(str(primary_timeframe or ""))
    if seconds is None or seconds <= 0:
        raise ValueError("source coverage roles require the frozen primary timeframe")
    if "PRIMARY" not in roles.values():
        raise ValueError("source coverage roles omit the primary dataset")
    for row in rows:
        role = roles[row["datasetKey"]]
        period = workflow_timeframe_seconds(str(row.get("timeframe") or ""))
        if (row.get("coverageRole") != role or period is None
                or (role == "PRIMARY" and period != seconds)
                or (role == "LOWER_DISTRIBUTION" and period >= seconds)
                or (role == "HIGHER_CONTEXT" and period <= seconds)):
            raise ValueError("source coverage role differs from the frozen timeframe role")
    return dict(roles)


def validate_context_history(
    rows: list[Mapping[str, Any]], *, requirements: Any, evaluation_start: Any,
) -> dict[str, int]:
    """Count only actual available history at the frozen first score clock."""
    contexts = {row["datasetKey"]: row for row in rows if row.get("coverageRole") == "HIGHER_CONTEXT"}
    if not contexts:
        if requirements not in (None, {}):
            raise ValueError("context history requirements have no higher-context datasets")
        return {}
    if (not isinstance(requirements, Mapping) or set(requirements) != set(contexts)
            or any(isinstance(value, bool) or not isinstance(value, int) or value <= 0
                   for value in requirements.values())):
        raise ValueError("compiled context history requirements must match every higher-context dataset")
    try:
        instant = (evaluation_start if isinstance(evaluation_start, datetime) else
                   datetime.fromisoformat(str(evaluation_start).replace("Z", "+00:00")))
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError
        instant = instant.astimezone(timezone.utc)
    except (TypeError, ValueError) as exc:
        raise ValueError("context history requires the frozen first evaluation clock") from exc
    from ati_shared_sdk.common.market_data.context_coverage import context_available_prefix_count

    for key, row in contexts.items():
        bounds = row["window"]
        lower, upper = (datetime.fromisoformat(str(bounds[field]).replace("Z", "+00:00"))
                        for field in ("startTime", "endTime"))
        if not lower <= instant <= upper:
            raise ValueError("context history evaluation is outside the requested window")
        available = context_available_prefix_count(row, as_of=instant)
        if available < requirements[key]:
            raise ValueError(f"context history is insufficient at the first evaluation: {key}; "
                             f"required={requirements[key]}; available={available}")
    return dict(requirements)


def prepared_context_prefix_counts(
    rows: list[Mapping[str, Any]], prepared: Mapping[str, Any], *, evaluation_start: Any,
) -> dict[str, int]:
    """Bind the certified prefix to the bounds the worker will actually load."""
    contexts = [row for row in rows if row.get("coverageRole") == "HIGHER_CONTEXT"]
    if not contexts:
        return {}
    from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION

    if prepared.get("readSemanticsVersion") != BAR_READ_SEMANTICS_VERSION:
        raise ValueError("prepared context requires current bar read semantics")
    references = prepared.get("references")
    present = {row.get("datasetKey") for row in references or [] if isinstance(row, Mapping)}
    if not {row["datasetKey"] for row in contexts}.issubset(present):
        raise ValueError("prepared context requires nonempty references for every higher-context source")
    by_key = {row["datasetKey"]: row for row in contexts}
    for reference in references:
        source = by_key.get(reference.get("datasetKey"))
        if source is None:
            continue
        metadata = reference.get("metadata")
        if (not isinstance(metadata, Mapping)
                or metadata.get("readSemanticsVersion") != BAR_READ_SEMANTICS_VERSION):
            raise ValueError("prepared context reference differs from the pinned source identity")
    starts, ends = prepared.get("datasetStartTimes"), prepared.get("datasetEndTimes")
    if not isinstance(starts, Mapping) or not isinstance(ends, Mapping):
        raise ValueError("native context requires actual prepared dataset bounds")
    from ati_shared_sdk.common.market_data.context_coverage import context_available_prefix_count

    def instant(value: Any) -> datetime:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError("prepared context bounds must be timezone-aware")
        return result.astimezone(timezone.utc)
    evaluation = instant(evaluation_start)
    read_windows = prepared.get("contextReadWindows")
    if read_windows is not None and (not isinstance(read_windows, Mapping) or set(read_windows) != set(by_key)):
        raise ValueError("prepared context phase read windows are incomplete")
    counts = {}
    for row in contexts:
        key = row["datasetKey"]
        lower, upper = instant(starts.get(key)), instant(ends.get(key))
        if read_windows is not None:
            endpoint_map = prepared.get("datasetEndExclusive")
            exclusive = (endpoint_map.get(key) if isinstance(endpoint_map, Mapping)
                         else prepared.get("endExclusive"))
            if exclusive is not True:
                raise ValueError("prepared context requires its frozen end-exclusive phase read")
            frozen = read_windows[key]
            if (not isinstance(frozen, Mapping) or set(frozen) != {"startTime", "endTime"}
                    or (lower, upper) != (instant(frozen["startTime"]), instant(frozen["endTime"]))):
                raise ValueError("actual prepared context bounds differ from its frozen phase read window")
            for reference in references:
                if reference.get("datasetKey") != key:
                    continue
                metadata = reference["metadata"]
                first, last = instant(metadata.get("chunkStartTime")), instant(metadata.get("chunkEndTime"))
                if not lower <= first <= last < upper:
                    raise ValueError("prepared context chunk leaves its frozen half-open phase read window")
        read_window = row["contextProof"]["readWindow"]
        if not instant(read_window["startTime"]) <= lower <= evaluation <= upper <= instant(read_window["endTime"]):
            raise ValueError("prepared context bounds leave the certified read window or omit its evaluation clock")
        counts[key] = context_available_prefix_count(row, as_of=evaluation, lower_bound=lower)
    return counts


def validate_prepared_context_history(
    rows: list[Mapping[str, Any]], prepared: Mapping[str, Any], *, requirements: Any, evaluation_start: Any,
) -> None:
    requirements = validate_context_history(rows, requirements=requirements, evaluation_start=evaluation_start)
    counts = prepared_context_prefix_counts(rows, prepared, evaluation_start=evaluation_start)
    for key, available in counts.items():
        if available < requirements[key]:
            raise ValueError(f"prepared context history is insufficient at the first evaluation: {key}; "
                             f"required={requirements[key]}; available={available}")


def validate_snapshot_bar_coverage(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    policy = coverage_policy(snapshot)
    if policy is None:
        raise ValueError('explicit frozen bar coverage policy is missing')
    rows = validate_source_bar_coverage(snapshot.get('sourceBarCoverage'), policy=policy,
        start=snapshot.get('startTime'), end=snapshot.get('endTime'),
        source_windows=snapshot.get("contextSourceWindows"), observed_only=True)
    expected = {f"{str(row.get('symbol') or '').upper()}|{str(row.get('timeframe') or '').lower()}"
                for row in snapshot.get('datasets', []) if isinstance(row, Mapping)}
    actual = {str(row.get('datasetKey') or '') for row in rows}
    references = {str(row.get('datasetKey') or ''): row for row in snapshot.get('references', [])
                  if isinstance(row, Mapping)}
    if (not expected or actual != expected or len(rows) != len(expected) or set(references) != expected
            or len(snapshot.get("datasets", [])) != len(expected)
            or len(snapshot.get("references", [])) != len(expected)):
        raise ValueError('source bar coverage must match every frozen dataset and reference')
    roles = validate_coverage_roles(rows, snapshot.get("datasetRoles"), primary_timeframe=snapshot.get("timeframe"))
    deferred = snapshot.get("coverageDeferredToReplay") is True and all(
        row.get("coverageBasis") == "OBSERVED_TIMESTAMPS" and row.get("observationStatus") == "UNKNOWN"
        for row in rows)
    if not deferred:
        validate_context_history(rows, requirements=snapshot.get("contextHistoryRequirements"),
                                 evaluation_start=snapshot.get("contextEvaluationStartTime"))
    # UNKNOWN selection never certifies warmup. Native preparation must replace
    # it with a physical observation; request validation still enforces prefix.
    for row in rows:
        reference = references[row['datasetKey']]
        if roles is not None and reference.get("coverageRole") != roles[row["datasetKey"]]:
            raise ValueError("source bar coverage role differs from the frozen catalog reference")
        if row.get("coverageRole") == "HIGHER_CONTEXT" and snapshot.get("contextSourceWindows") is not None:
            if reference.get("requestedWindow") != snapshot["contextSourceWindows"][row["datasetKey"]]:
                raise ValueError("context reference window differs from the frozen source window")
    return rows


def phase_context_evaluation_start(snapshot: Mapping[str, Any], rows: list[Mapping[str, Any]]) -> str | None:
    """Use the first expected primary completion, never a later ready bar."""
    if not any(row.get("coverageRole") == "HIGHER_CONTEXT" for row in rows):
        return None
    def instant(value: Any) -> datetime:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("context evaluation bounds must be timezone-aware")
        return result.astimezone(timezone.utc)
    original = instant(snapshot.get("contextEvaluationStartTime"))
    lower, upper = instant(snapshot.get("startTime")), instant(snapshot.get("endTime"))
    from .observed_coverage import is_observed
    if all(is_observed(row) for row in rows):
        actual = [instant(row['firstAvailableAt']) for row in rows
                  if row.get('coverageRole') == 'PRIMARY' and row.get('firstAvailableAt') is not None]
        evaluation = max(original, lower, min(actual) if actual else lower)
        if evaluation > upper:
            raise ValueError('actual evaluation clock is outside the phase window')
        return evaluation.isoformat().replace('+00:00', 'Z')
    starts = []
    for row in rows:
        if row.get("coverageRole") != "PRIMARY":
            continue
        step = timeframe_step(row["timeframe"])
        for session in row["sessions"]:
            opened, closed = instant(session["sessionOpen"]), instant(session["sessionClose"])
            first = opened + max(0, -(-(lower - opened) // step)) * step
            if first < min(closed, upper):
                starts.append(min(first + step, closed))
    if not starts:
        raise ValueError("context evaluation requires an expected primary scoring bar")
    evaluation = max(original, min(starts))
    if evaluation > upper:
        raise ValueError("context evaluation is outside the phase window")
    return evaluation.isoformat().replace("+00:00", "Z")


def context_phase_read_windows(
    rows: list[Mapping[str, Any]], source_windows: Any, *, start: Any, end: Any,
) -> dict[str, dict[str, str]] | None:
    """One deterministic loaded prefix per phase, never future phase data."""
    if source_windows is None:
        return None
    keys = {row["datasetKey"] for row in rows if row.get("coverageRole") == "HIGHER_CONTEXT"}
    if not isinstance(source_windows, Mapping) or set(source_windows) != keys:
        raise ValueError("frozen context source windows must match every higher-context dataset")
    def instant(value: Any) -> datetime:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError("context source windows require timezone-aware bounds")
        return result.astimezone(timezone.utc)
    start, end = instant(start), instant(end)
    result = {}
    for key in sorted(keys):
        bounds = source_windows[key]
        if not isinstance(bounds, Mapping) or set(bounds) != {"startTime", "endTime"}:
            raise ValueError("frozen context source window is malformed")
        lower, upper = instant(bounds["startTime"]), instant(bounds["endTime"])
        if not lower <= start < end <= upper:
            raise ValueError("context scoring phase leaves its frozen source window")
        result[key] = {"startTime": lower.isoformat().replace("+00:00", "Z"),
                       "endTime": end.isoformat().replace("+00:00", "Z")}
    return result

def request_bar_coverage_fields(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    policy = coverage_policy(snapshot)
    if policy is None:
        return {}
    raw = snapshot.get('sourceBarCoverage')
    if not isinstance(raw, list) or not raw:
        raise ValueError('frozen source bar coverage is missing')
    # Phase snapshots retain the original source manifest but narrow start/end.
    # Recount from exact missing grid ranges; never borrow the full-window ratio.
    from .observed_coverage import normalize
    rows = [normalize(row, start=snapshot.get('startTime'), end=snapshot.get('endTime'))
            for row in raw]
    scoped = {**snapshot, 'sourceBarCoverage': rows}
    if all(row.get('observationStatus') == 'UNKNOWN' for row in rows):
        # Legacy frozen annotations are also selection, not actual prefix proof.
        # Construction may defer; the native request validator never does.
        scoped['coverageDeferredToReplay'] = True
    evaluation = phase_context_evaluation_start(snapshot, rows)
    if evaluation is not None:
        scoped["contextEvaluationStartTime"] = evaluation
    rows = validate_snapshot_bar_coverage(scoped)
    fields = {'researchBarCoveragePolicy': policy, 'researchSourceBarCoverage': rows}
    if snapshot.get("datasetRoles") is not None:
        fields.update(researchDatasetRoles=deepcopy(snapshot["datasetRoles"]),
                      researchContextHistoryRequirements=deepcopy(snapshot.get("contextHistoryRequirements", {})),
                      researchContextEvaluationStartTime=scoped.get("contextEvaluationStartTime"))
    if snapshot.get("contextSourceWindows") is not None:
        fields.update(researchContextSourceWindows=deepcopy(snapshot["contextSourceWindows"]),
                      researchContextReadWindows=context_phase_read_windows(rows, snapshot["contextSourceWindows"],
                          start=snapshot.get("startTime"), end=snapshot.get("endTime")))
    return fields
