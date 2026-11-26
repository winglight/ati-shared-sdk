"""Completion evidence for archived, fixed-interval execution bars."""
from collections.abc import Mapping
from datetime import datetime, timedelta

from ..workflow_timeframes import normalize_workflow_timeframe_token, workflow_timeframe_seconds
from .observed_coverage import BASIS, SCHEMA, instant, normalize


_FLAGS = ("is_closed", "isClosed", "closed")


def closed_bar_status(row: Mapping) -> bool | None:
    flags = [row[key] for key in _FLAGS if row.get(key) is not None]
    return all(flag is True for flag in flags) if flags else None


def archived_completion_cutoff(manifest: Mapping, dataset_key: str, *, now: datetime) -> datetime | None:
    """Use the elapsed, verified read window as a bound, never as a row count."""
    if manifest.get("referencePreparationComplete") is not True:
        return None
    try:
        bound = instant(manifest["datasetEndTimes"][dataset_key])
        exclusive_end = (manifest.get("datasetEndExclusive") or {}).get(dataset_key, manifest.get("endExclusive"))
        if exclusive_end is False:
            bound += timedelta(microseconds=1)
        selection = (manifest.get("referenceSelectionStartedAtByDataset") or {}).get(dataset_key)
        if selection is not None:
            return bound if bound <= instant(selection) <= now else None
        for item in manifest.get("nativeObservedBarCoverage", ()):
            if item.get("datasetKey") != dataset_key or item.get("schemaVersion") != SCHEMA or item.get("coverageBasis") != BASIS:
                continue
            window = item["window"]
            observed = normalize(item, start=window["startTime"], end=window["endTime"])
            if observed["observedBars"] and bound == instant(window["endTime"]) <= now:
                return bound
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return None
    return None


def confirm_archived_bar(row: dict, *, timeframe: str, cutoff: datetime | None) -> None:
    """Set the runtime flag only when no explicit evidence contradicts the clock."""
    if closed_bar_status(row) is not None:
        return
    token = normalize_workflow_timeframe_token(timeframe)
    if token is None or token[-1] not in "smh":
        return
    seconds = workflow_timeframe_seconds(token)
    try:
        stamp = row["timestamp"]
        if not isinstance(stamp, datetime) or stamp.utcoffset() != timedelta(0) or stamp.timestamp() % seconds:
            return
        if any(row[key] not in {"start", "bar_start"} for key in ("timestampRole", "timestampLabel", "clockLabel", "barTimeSemantics")
               if row.get(key) is not None):
            return
        close = stamp + timedelta(seconds=seconds)
        for key in ("end", "aggregationBoundary", "availableAt", "available_at", "revisionAvailableAt", "revision_available_at"):
            value = row.get(key)
            if value is not None and instant(value) != close:
                return
        explicit_close = row.get("end") is not None and any(row.get(key) is not None for key in ("availableAt", "available_at"))
        if explicit_close or (cutoff is not None and close <= cutoff):
            row["is_closed"] = True
    except (KeyError, OverflowError, TypeError, ValueError):
        return
