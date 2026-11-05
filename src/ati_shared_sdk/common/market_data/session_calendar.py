"""Canonical v1 calendar and explicit projection of frozen coverage to a phase."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, StrictBool
from ati_shared_sdk.common.market_data.research_coverage import slice_bar_coverage, timeframe_step

FROZEN_CALENDAR_CATALOG_IDENTITIES = "frozenCalendarCatalogIdentities"
CALENDAR_CATALOG_FIELDS = (
    ("datasetVersion", "sourceDatasetVersions"),
    ("manifestHash", "sourceManifestHashes"),
)


def original_calendar_catalog_identity(profile: Mapping[str, Any], manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    """Restore only the admission identity. Execution consumes current evidence."""
    original = manifest.get(FROZEN_CALENDAR_CATALOG_IDENTITIES)
    if original is None:
        return profile
    if not isinstance(original, Mapping) or not original:
        raise ValueError("no_overnight_calendar_original_catalog_invalid")
    coverage, seen = [], set()
    for row in profile["coverage"]:
        key = row["datasetKey"]
        if key not in original:
            coverage.append(row)
            continue
        frozen = original[key]
        source_fields = {field for field, _ in CALENDAR_CATALOG_FIELDS}
        if (key in seen or not isinstance(frozen, Mapping)
                or set(frozen) - {"coverageEndTime"} != source_fields
                or any(not isinstance(frozen[field], str) or not frozen[field]
                       or row[field] != (manifest.get(source) or {}).get(key)
                       for field, source in CALENDAR_CATALOG_FIELDS)
                or all(row[field] == frozen[field] for field, _ in CALENDAR_CATALOG_FIELDS)):
            raise ValueError("no_overnight_calendar_original_catalog_invalid")
        seen.add(key)
        original_row = {**row, **{field: frozen[field] for field in source_fields}}
        if "coverageEndTime" in frozen:
            end = _stamp(frozen["coverageEndTime"])
            if (end != _stamp(profile["window"]["endTime"])
                    or datetime.fromisoformat(_stamp(row["window"]["endTime"]))
                    != datetime.fromisoformat(end) + timedelta(microseconds=1)
                    or (manifest.get("datasetEndExclusive") or {}).get(key)
                    or key in (manifest.get("registeredEmptyTailProofs") or {})):
                raise ValueError("no_overnight_calendar_original_catalog_invalid")
            original_row["window"] = {**row["window"], "endTime": end}
        coverage.append(original_row)
    if seen != set(original):
        raise ValueError("no_overnight_calendar_original_catalog_invalid")
    return {**profile, "coverage": coverage}


def is_fully_missing_session(coverage: Mapping[str, Any], session: Mapping[str, Any]) -> bool:
    """Recognize an entire empty intraday session, never a clipped/partial gap.

    Callers first validate the source coverage. Keep the exchange window and
    missing-bar evidence intact: this predicate neither removes nor fills bars.
    """
    try:
        step = timeframe_step(coverage['timeframe'])
        opened, closed = (datetime.fromisoformat(_stamp(session[key]))
                          for key in ('sessionOpen', 'sessionClose'))
        window = coverage['window']
        lower, upper = (datetime.fromisoformat(_stamp(window[key]))
                        for key in ('startTime', 'endTime'))
        expected = session['expectedBars']
        gaps = session['missingBarRanges']
        return (
            timedelta(0) < step < timedelta(days=1)
            and lower <= opened < closed <= upper
            and type(expected) is int and expected > 0
            and expected == -(-(closed - opened) // step)
            and type(session['observedBars']) is int and session['observedBars'] == 0
            and type(session['missingBars']) is int and session['missingBars'] == expected
            and all(type(session[key]) is int and session[key] == 0
                    for key in ('duplicateBars', 'offGridBars'))
            and isinstance(gaps, list) and len(gaps) == 1
            and type(gaps[0]['missingBars']) is int and gaps[0]['missingBars'] == expected
            and _stamp(gaps[0]['startTime']) == _stamp(session['sessionOpen'])
            and _stamp(gaps[0]['endTime']) == _stamp(session['sessionClose'])
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


class CalendarProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schemaVersion: str
    session: str
    source: str
    window: dict[str, str]
    coverage: list[dict[str, Any]]
    requireCompleteCoverage: StrictBool | None = None
    timezones: dict[str, str] | None = None
    timezone: str | None = None  # Explicit adapter for archived single-zone v1.


def _stamp(value: Any) -> str:
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("no_overnight_calendar_timezone_missing")
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _stamp(item) if key in {"startTime", "endTime", "sessionOpen", "sessionClose"}
                else _canonical(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return value


def calendar_session_window(row: Mapping[str, Any]) -> dict[str, Any]:
    """Keep canonical exchange boundaries and any certified matching intervals."""
    fields = ("date", "startTime", "endTime", "sessionOpen", "sessionClose")
    return _canonical({**{key: row[key] for key in fields},
                       **({"matchingIntervals": row["matchingIntervals"]}
                          if "matchingIntervals" in row else {})})


def canonical_calendar(profile: Mapping[str, Any]) -> dict[str, Any]:
    model = CalendarProfile.model_validate(profile)
    if (model.schemaVersion != "no-overnight-session-calendar.v1" or model.session not in {"RTH", "ETH"}
            or model.source != "studio-market-data.exact-session-coverage" or not model.coverage
            or set(model.window) != {"startTime", "endTime"}):
        raise ValueError("no_overnight_calendar_source_proof_invalid")
    zones = {}
    for row in model.coverage:
        symbol, zone = row.get("symbol"), row.get("timezone")
        if not isinstance(symbol, str) or not isinstance(zone, str) or row.get("session") != model.session:
            raise ValueError("no_overnight_calendar_profile_mismatch")
        ZoneInfo(zone)
        if symbol in zones and zones[symbol] != zone:
            raise ValueError("no_overnight_calendar_profile_mismatch")
        zones[symbol] = zone
        if model.session == "ETH":
            # ETH is never inferred from a generic futures calendar or the
            # native higher-context contract. Recheck its bounded, canonical
            # source evidence even when a caller only canonicalizes a profile.
            window = row.get("window")
            if row.get("coverageRole") == "HIGHER_CONTEXT" or not isinstance(window, Mapping):
                raise ValueError("no_overnight_calendar_source_proof_invalid")
            slice_bar_coverage(row, start=window.get("startTime"), end=window.get("endTime"))
    if (model.timezones is None and model.timezone is None
            or model.timezones is not None and model.timezones != zones
            or model.timezone is not None and set(zones.values()) != {model.timezone}):
        raise ValueError("no_overnight_calendar_profile_mismatch")
    result = model.model_dump(exclude={"timezone"}, exclude_none=True)
    result["timezones"] = zones
    return _canonical(result)


def project_calendar(profile: Mapping[str, Any], windows: Any, *, start: Any, end: Any):
    """Recount from certified missing labels; preserve exact source/rule identity."""
    profile = canonical_calendar(profile)
    lower, upper = _stamp(start), _stamp(end)
    if not profile["window"]["startTime"] <= lower < upper <= profile["window"]["endTime"]:
        raise ValueError("no_overnight_frozen_window_mismatch")
    if not isinstance(windows, list):
        raise ValueError("no_overnight_calendar_coverage_windows_mismatch")
    def rows(coverage):
        return [{**calendar_session_window(item), "symbol": row["symbol"], "session": profile["session"]}
                for row in coverage for item in row["sessions"]]
    if _canonical(windows) != rows(profile["coverage"]):
        raise ValueError("no_overnight_calendar_coverage_windows_mismatch")
    selected = [slice_bar_coverage(row, start=lower, end=upper) for row in profile["coverage"]]
    result = deepcopy(profile)
    result.update(window={"startTime": lower, "endTime": upper}, coverage=selected)
    return rows(selected), result
