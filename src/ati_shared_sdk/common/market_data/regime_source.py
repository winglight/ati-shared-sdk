"""Calendar/source metadata for existing frozen Redis reference bars.

No acquisition, cache, calendar heuristics, or observed-row adjacency is added.
The profile and schedule are the same exact RTH contract used by source coverage.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
import hashlib
import json
from typing import Any
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.strategy_semantics.regime_market_data import REGIME_SOURCE_SCHEMA_VERSION
from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile
from ati_shared_sdk.common.market_data.read_semantics import DATABENTO_CONTRACT_SEGMENT_SEMANTICS

REGIME_CALENDAR_VERSION = "studio-exact-rth-regime.v1"


def _time(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("source clock requires an explicit offset")
    return parsed.astimezone(UTC)


def _text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _dataset(manifest: Mapping[str, Any], field: str, key: str) -> Any:
    values = manifest.get(field)
    return values.get(key) if isinstance(values, Mapping) else None


def attach_regime_source_metadata(
    rows: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any], *, symbol: str, timeframe: str,
) -> list[dict[str, Any]]:
    """Attach evidence, keeping provider prices, clocks and event count untouched.

    Legacy references without a persisted selection/completion observation are
    left unchanged. They cannot acquire evidence by being read at a later time.
    Unsupported metadata is represented as an explicit per-row bridge error.
    """
    key = f"{symbol.strip().upper()}|{timeframe.removeprefix('bar_').lower()}"
    selected = _dataset(manifest, "referenceSelectionStartedAtByDataset", key)
    prepared = _dataset(manifest, "referencePreparedAtByDataset", key)
    if selected is None or prepared is None or not rows:
        return [dict(row) for row in rows]
    base: dict[str, Any] = {"schemaVersion": REGIME_SOURCE_SCHEMA_VERSION, "actualPIT": False}
    try:
        selection, preparation = _time(selected), _time(prepared)
        if preparation < selection or manifest.get("referencePreparationComplete") is not True:
            raise ValueError("source_preparation_not_complete")
        base.update(referenceSelectionStartedAt=_text(selection), referencePreparedAt=_text(preparation),
                    snapshotObservedAt=_text(preparation), sourceIdentityPinned=manifest.get("sourceIdentityPinned") is True)
        profile = _dataset(manifest, "datasetProfiles", key)
        if not isinstance(profile, Mapping):
            raise ValueError("source_profile_unavailable")
        instrument = profile.get("instrumentId")
        if not isinstance(instrument, str) or not instrument.endswith("." + symbol):
            raise ValueError("source_instrument_mismatch")
        # This bridge selects the existing exact RTH profile. It does not claim
        # a generic weekday/CMES schedule supplies product-specific Globex ETH.
        exact = exact_session_profile(profile.get("calendar"), "RTH", instrument, timeframe)
        step = timedelta(seconds=_seconds(timeframe))
        daily = timeframe == "1d"
        if daily and profile.get("useRTH") is not True:
            raise ValueError("daily_source_session_unproven")
        identities = {}
        for field, output in (("sourceDatasetVersions", "sourceDatasetVersion"), ("sourceManifestHashes", "sourceManifestHash"),
                              ("datasetVersions", "viewDatasetVersion"), ("manifestHashes", "viewManifestHash")):
            value = _dataset(manifest, field, key)
            if not isinstance(value, str) or not value:
                raise ValueError("source_identity_unavailable")
            identities[output] = value
        base.update(identities)
        references = [entry for entry in manifest.get("references", []) if entry.get("datasetKey") == key]
        payloads = sorted(entry.get("checksum", "") for entry in references)
        if not payloads or any(not isinstance(value, str) or len(value) != 64 for value in payloads):
            raise ValueError("source_payload_identity_unavailable")
        adjustment = _dataset(manifest, "adjustmentIdentities", key)
        if not isinstance(adjustment, Mapping):
            raise ValueError("source_adjustment_identity_unavailable")
        view = adjustment.get("adjustmentView")
        if view != manifest.get("adjustmentView") or view not in {"raw", "point_in_time_raw", "qfq_split", "hfq_split"}:
            raise ValueError("source_adjustment_identity_mismatch")
        # QueryService._adjust_rows leaves non-equity/ETF futures untouched even
        # under the legacy qfq/hfq default. Per-row attested Databento semantics
        # below must still prove this future is actually unadjusted.
        unadjusted_future = instrument.startswith("future.") and profile.get("assetClass") == "future"
        if view not in {"raw", "point_in_time_raw"} and not unadjusted_future:
            # Current provider pages can re-read corporate actions while a query
            # is running. The start-observed action hash is not a frozen action
            # set. Do not attest those dynamically adjusted pages here.
            raise ValueError("dynamic_adjustment_snapshot_unproven")
        observed = _time(adjustment.get("observedAt"))
        base["adjustmentObservedAt"] = _text(observed)
        base["requestedAdjustmentView"] = view
        if unadjusted_future and profile.get("priceAdjustment") not in (None, "none"):
            raise ValueError("source_adjustment_identity_mismatch")
        method = "none" if unadjusted_future else profile.get("priceAdjustment") or "none"
        # Build only requested years plus the previous full year, which supplies
        # calendar predecessor evidence for a first row after a year boundary.
        stamps = [_time(row.get("timestamp")) for row in rows]
        import exchange_calendars as calendars
        schedule = calendars.get_calendar(exact.schedule,
            start=f"{min(stamps).year - 1}-01-01", end=f"{max(stamps).year}-12-31").schedule
        sessions = [(str(label.date()), _time(item["open"].to_pydatetime()), _time(item["close"].to_pydatetime()))
                    for label, item in schedule.iterrows()]
        opens = [entry[1] for entry in sessions]
        by_day = {entry[0]: index for index, entry in enumerate(sessions)}
        calendar_version = f"{REGIME_CALENDAR_VERSION}:exchange_calendars-{calendars.__version__}"
        data_version = "regime-source-" + _digest({
            **identities, "payloadChecksums": payloads, "profile": dict(profile),
            "adjustment": dict(adjustment), "calendarId": exact.name,
            "calendarVersion": calendar_version, "session": "RTH",
            "readSemanticsVersion": manifest.get("readSemanticsVersion"),
        })
        config = {"symbol": symbol, "priceField": "close", "timeframe": timeframe,
                  "session": "RTH", "timezone": exact.timezone, "calendarId": exact.name,
                  "calendarVersion": calendar_version, "adjustmentMethod": method,
                  "dataVersion": data_version, "timestampLabel": "start", "snapshotMode": "retrospective"}
        if instrument.startswith("future."):
            config["continuousContractMethod"] = "expiration_utc_date"
        else:
            config["contract"] = instrument
            if method == "none":
                base["rawEquityCorporateActionsUnverified"] = True
        if method != "none":
            config["adjustmentVersion"] = "adjustment-" + _digest({"profile": dict(profile), "identity": dict(adjustment)})
        base["dataConfig"] = config
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        base["error"] = str(exc)
        return [{**dict(row), "regimeSource": dict(base)} for row in rows]

    result = []
    for row, stamp in zip(rows, stamps, strict=True):
        source = dict(base)
        try:
            if daily:
                index = by_day.get(stamp.astimezone(ZoneInfo(exact.timezone)).date().isoformat(), -1)
            else:
                index = bisect_right(opens, stamp) - 1
            if index < 0:
                raise ValueError("off_calendar_grid")
            day, opened, closed = sessions[index]
            if daily:
                label = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(exact.timezone)).astimezone(UTC)
                if stamp != label:
                    raise ValueError("off_calendar_grid")
                end = closed
                previous = sessions[index - 1][2] if index else None
            else:
                if not opened <= stamp < closed or (stamp - opened) % step:
                    raise ValueError("off_calendar_grid")
                end = min(stamp + step, closed)
                if end < stamp + step and profile.get("useRTH") is not True:
                    raise ValueError("partial_source_bar_unproven")
                previous = stamp if stamp > opened else sessions[index - 1][2] if index else None
            source["calendar"] = {"barEnd": _text(end), "sessionId": day,
                                  "expectedPreviousEnd": _text(previous) if previous else None,
                                  "sessionExpectedBarCount": 1 if daily else -(-(closed - opened) // step)}
            if instrument.startswith("future."):
                if (row.get("sourceRegimeSemantics") != DATABENTO_CONTRACT_SEGMENT_SEMANTICS
                        or row.get("sourceContinuousContractMethod") != "expiration_utc_date"
                        or row.get("sourcePriceAdjustment") != "none"
                        or not isinstance(row.get("sourceContract"), str) or not row["sourceContract"]):
                    raise ValueError("source_contract_segments_unavailable")
                source["contract"] = row["sourceContract"]
            else:
                source["contract"] = instrument
        except (ValueError, TypeError, KeyError) as exc:
            source["error"] = str(exc)
        result.append({**dict(row), "regimeSource": source})
    return result


def _seconds(timeframe: str) -> int:
    if (not isinstance(timeframe, str) or len(timeframe) < 2 or not timeframe[:-1].isdigit()
            or timeframe[-1] not in "mhd" or int(timeframe[:-1]) < 1
            or timeframe.endswith("d") and timeframe != "1d"):
        raise ValueError("unsupported_regime_timeframe")
    return int(timeframe[:-1]) * {"m": 60, "h": 3600, "d": 86400}[timeframe[-1]]
