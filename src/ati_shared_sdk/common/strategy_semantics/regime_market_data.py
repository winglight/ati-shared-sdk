"""Adapt frozen provider frames without inventing historical availability.

Cloud's existing reference reader supplies ``regimeSource`` from its persisted
source manifest and independent exchange calendar. Bare OHLCV is never treated
as point-in-time evidence. Retrospective logical clocks are explicitly separate
from source observation/publication clocks.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

REGIME_MARKET_DATA_BRIDGE_VERSION = "regime_market_data_bridge.v1"
REGIME_SOURCE_SCHEMA_VERSION = "studio_regime_source.v1"
RETROSPECTIVE_AVAILABILITY_BASIS = "logical_bar_close_retrospective_snapshot"
_IDENTITY_FIELDS = (
    "symbol", "contract", "continuousContractMethod", "priceField", "timeframe", "session",
    "timezone", "calendarId", "calendarVersion", "adjustmentMethod", "adjustmentVersion",
    "adjustmentRevisionAvailableAt", "dataVersion", "timestampLabel",
)
_PROVENANCE_FIELDS = (
    "sourceDatasetVersion", "sourceManifestHash", "viewDatasetVersion", "viewManifestHash",
    "snapshotObservedAt", "referencePreparedAt", "referenceSelectionStartedAt", "adjustmentObservedAt",
    "sourceRevisionAvailableAt", "sourceAvailableAt",
    "sourceIdentityPinned",
)


def _instant(value: Any) -> datetime | None:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def adapt_regime_market_rows(
    rows: Sequence[Mapping[str, Any]], data_config: Mapping[str, Any], *, session_boundary: str = "reset",
) -> list[dict[str, Any]]:
    """Return one aligned copy per event; never sort, filter, fill or renumber.

    Explicit already-resolved frames retain the existing SDK contract. Only a
    versioned source sidecar can supply provider-frame calendar facts. A source
    mismatch invalidates that row rather than silently rebinding the request.
    """
    result = []
    for original in rows:
        row = deepcopy(dict(original))
        source = row.get("regimeSource")
        if not isinstance(source, Mapping):
            result.append(row)
            continue
        identity = source.get("dataConfig")
        error = source.get("error")
        if source.get("schemaVersion") != REGIME_SOURCE_SCHEMA_VERSION or not isinstance(identity, Mapping):
            error = error or "source_metadata_unavailable"
        elif any(identity.get(key) != data_config.get(key) for key in _IDENTITY_FIELDS):
            error = "source_data_identity_mismatch"
        if source.get("rawEquityCorporateActionsUnverified") is True and session_boundary == "carry":
            error = "raw_equity_carry_corporate_actions_unproven"
        for key in _PROVENANCE_FIELDS:
            if key in source:
                row[key] = deepcopy(source[key])
        row["marketDataBridgeVersion"] = REGIME_MARKET_DATA_BRIDGE_VERSION
        row["regimeSourceVersion"] = source.get("schemaVersion")
        row["actualPIT"] = source.get("actualPIT") is True and data_config.get("snapshotMode", "point_in_time") == "point_in_time"
        if error:
            row.update(is_closed=False, regimeBridgeError=error)
            result.append(row)
            continue
        clock = source.get("calendar")
        if not isinstance(clock, Mapping) or any(key not in clock for key in ("barEnd", "sessionId", "expectedPreviousEnd")):
            row.update(is_closed=False, regimeBridgeError="calendar_evidence_unavailable")
            result.append(row)
            continue
        end = _instant(clock["barEnd"])
        existing_end = row.get("barEnd", row.get("end"))
        if end is None or (existing_end is not None and _instant(existing_end) != end):
            row.update(is_closed=False, regimeBridgeError="source_bar_end_conflict")
            result.append(row)
            continue
        identity_conflict = any(key in row and row[key] != identity.get(key)
            for key in ("symbol", "timeframe", "session", "calendarId", "calendarVersion", "dataVersion"))
        continuity_conflict = ("sessionId" in row and row["sessionId"] != clock["sessionId"])
        if "expectedPreviousEnd" in row:
            expected = clock["expectedPreviousEnd"]
            supplied = row["expectedPreviousEnd"]
            continuity_conflict = continuity_conflict or ((expected is None) != (supplied is None)) or (
                expected is not None and _instant(expected) != _instant(supplied))
        if identity_conflict or continuity_conflict:
            row.update(is_closed=False, regimeBridgeError="source_row_identity_conflict")
            result.append(row)
            continue
        row.update({key: deepcopy(clock[key]) for key in ("barEnd", "sessionId", "expectedPreviousEnd")})
        if "sessionExpectedBarCount" in clock:
            row["sessionExpectedBarCount"] = clock["sessionExpectedBarCount"]
        row.update({key: identity[key] for key in ("symbol", "timeframe", "session", "calendarId", "calendarVersion", "dataVersion")})
        if source.get("contract") is not None:
            if row.get("contract") is not None and row["contract"] != source["contract"]:
                row.update(is_closed=False, regimeBridgeError="source_contract_conflict")
                result.append(row)
                continue
            row["contract"] = source["contract"]
        if data_config.get("snapshotMode", "point_in_time") == "retrospective":
            # Completion is bounded by the persisted START of snapshot selection,
            # never by wall clock or by collection completion after a live bar.
            selection = _instant(source.get("referenceSelectionStartedAt"))
            if selection is None or end > selection:
                row.update(is_closed=False, regimeBridgeError="snapshot_bar_not_closed")
                result.append(row)
                continue
            if row.get("availableAt", row.get("available_at")) is not None:
                row["sourceAvailableAt"] = row.get("availableAt", row.get("available_at"))
            if row.get("revisionAvailableAt") is not None:
                row["sourceRevisionAvailableAt"] = row.pop("revisionAvailableAt")
            row["availableAt"] = clock["barEnd"]
            row["availabilityBasis"] = RETROSPECTIVE_AVAILABILITY_BASIS
            row["actualPIT"] = False
            # Never override explicit provisional markers.
            row.setdefault("is_closed", True)
        else:
            # Aliases are explicit source clocks, never a synthesized end clock.
            if "availableAt" not in row and "available_at" in row:
                row["availableAt"] = row["available_at"]
            row["availabilityBasis"] = "explicit_source_clock"
            # A later frozen snapshot cannot attest availability of its historical
            # prices. This flag must be explicitly supplied by the source.
            row["actualPIT"] = source.get("actualPIT") is True
            if not row["actualPIT"]:
                row.update(is_closed=False, regimeBridgeError="point_in_time_provenance_unavailable")
        result.append(row)
    return result
