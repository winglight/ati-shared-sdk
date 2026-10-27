"""Owned research over observed bars with explicit civil-clock flat deadlines.

These are strategy deadlines and accounting dates, never exchange sessions.
Only the timestamp projection selects accounting dates; no OHLC value or future
last-bar timestamp determines an execution cutoff.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.canonical_json import canonical_hash

MARKER = "OBSERVED_SOURCE_BARS_V1"
POLICY_VERSION = "research-observed-bar-days.v1"
OBSERVATION_BASIS = "OBSERVED_PRIMARY_BAR_LOCAL_DATES"
EQUITY_VERSION = "research-session-equity.observed-bar-days.v1"


def instant(value):
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("observed_bar_days_requires_aware_clock")
    return moment.astimezone(UTC)


def policy_for_request(request):
    context = getattr(request, "worker_context", None) or {}
    policy = getattr(getattr(request, "execution", None), "researchObservedBarPolicy", None)
    if callable(getattr(policy, "model_dump", None)):
        policy = policy.model_dump()
    if context.get("__cloudStudyDataPolicy__") != MARKER:
        if policy is not None:
            raise ValueError("observed_bar_days_owned_policy_required")
        return None
    source = getattr(request, "data_source", None)
    if source is None:
        source = getattr(request, "dataSource", None)
    complete = source.get("requireCompleteCoverage") if isinstance(source, Mapping) else getattr(source, "require_complete_coverage", None)
    bindings = getattr(request, "market_data_source_bindings", None)
    source_type = source.get("type") if isinstance(source, Mapping) else getattr(source, "type", None)
    # Cloud owns admission/grant validation and atomic Study registration. These
    # internal fields describe that persisted request, not a caller credential.
    # Default-provider reads have no registry binding; physical source identities
    # are still mandatory in bind_prepared/validate_prepared below.
    default_owned = (isinstance(bindings, Mapping) and not bindings
        and source_type == "market_data_service"
        and all(isinstance(context.get(key), str) and context[key].strip() for key in (
            "__cloudTenantId__", "__cloudUserId__", "__cloudStudyId__",
            "__cloudStudyEvaluationId__", "__cloudStudyAttemptId__",
            "__cloudStudyDataPolicyApprovalRef__")))
    if not (isinstance(context.get("__cloudStudyOperationId__"), str)
            and context["__cloudStudyOperationId__"].strip()
            and complete is False and isinstance(bindings, Mapping)
            and (bool(bindings) or default_owned)):
        raise ValueError("observed_bar_days_requires_owned_study_pinned_source_and_missing_bar_option")
    if (not isinstance(policy, Mapping) or set(policy) != {"schemaVersion", "timezone", "flatTime"}
            or policy.get("schemaVersion") != POLICY_VERSION
            or not isinstance(policy.get("timezone"), str)
            or (policy.get("flatTime") is not None and (
                not isinstance(policy["flatTime"], str)
                or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d:00", policy["flatTime"]) is None))):
        raise ValueError("observed_bar_days_requires_explicit_flat_clock")
    try:
        ZoneInfo(policy["timezone"])
    except (ValueError, KeyError) as exc:
        raise ValueError("observed_bar_days_invalid_timezone") from exc
    return dict(policy)


def _local(day, clock, zone):
    value = datetime.combine(day, clock, tzinfo=zone)
    # A nonexistent spring-forward wall clock is never fabricated. Repeated
    # clocks choose their first actual occurrence, consistently and causally.
    if value.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != value.replace(tzinfo=None):
        raise ValueError("observed_bar_flat_clock_does_not_exist")
    return value.astimezone(UTC)


def strategy_windows(policy, start, end, symbols, params):
    """Predetermined daily windows; independent of which later bars exist."""
    zone = ZoneInfo(policy["timezone"])
    start, end = instant(start), instant(end)
    day, last = start.astimezone(zone).date(), (end - timedelta(microseconds=1)).astimezone(zone).date()
    if policy["flatTime"] is None:
        if params:
            raise ValueError("observed_bar_days_intraday_flat_clock_required")
        return []
    clock = time.fromisoformat(policy["flatTime"])
    offset = max([float(p["forceCloseBeforeCloseMinutes"]) for p in params] or [0.0])
    rows = []
    while day <= last:
        opened = _local(day, time(), zone)
        closed = _local(day, clock, zone) + timedelta(minutes=offset)
        if closed <= opened or closed > _local(day + timedelta(days=1), time(), zone):
            raise ValueError("observed_bar_flat_clock_offset_invalid")
        for symbol in symbols:
            rows.append({"date": day.isoformat(), "symbol": symbol,
                         "startTime": opened.isoformat(), "endTime": closed.isoformat(),
                         "sessionOpen": opened.isoformat(), "sessionClose": closed.isoformat(),
                         "boundaryBasis": "EXPLICIT_STRATEGY_FLAT_CLOCK"})
        day += timedelta(days=1)
    return rows


def accounting_windows(policy, dates, start, end):
    zone = ZoneInfo(policy["timezone"])
    start, end = instant(start), instant(end)
    result = []
    for label in sorted(set(dates)):
        day = datetime.fromisoformat(label).date()
        opened = max(start, _local(day, time(), zone))
        closed = min(end, _local(day + timedelta(days=1), time(), zone))
        if opened < closed:
            result.append({"date": label, "startTime": opened.isoformat(), "endTime": closed.isoformat(),
                           "sessionOpen": opened.isoformat(), "sessionClose": closed.isoformat(),
                           "observationBasis": OBSERVATION_BASIS,
                           "accountingTimezone": policy["timezone"]})
    return result


def binding_hash(request):
    return canonical_hash({"policy": policy_for_request(request),
        "windows": getattr(request.execution, "noOvernightSessionWindows", None),
        "accounting": getattr(request.execution, "researchSessionWindows", None),
        "profile": getattr(request.execution, "noOvernightSessionProfile", None)})


def validate_prepared(request, manifest):
    policy = policy_for_request(request)
    if policy is None:
        return
    if manifest.get("observedBarDayPolicyHash") != binding_hash(request):
        raise ValueError("observed_bar_days_prepared_binding_mismatch")
    from ati_shared_sdk.common.market_data.preparation import _validate_bound_source_manifest
    _validate_bound_source_manifest(manifest, request.market_data_source_bindings)
    profile = getattr(request.execution, "noOvernightSessionProfile", None)
    if (not isinstance(profile, Mapping) or profile.get("schemaVersion") != POLICY_VERSION
            or profile.get("policy") != policy
            or profile.get("sourceDatasetVersions") != manifest.get("sourceDatasetVersions")
            or profile.get("sourceManifestHashes") != manifest.get("sourceManifestHashes")):
        raise ValueError("observed_bar_days_source_binding_mismatch")
    bounds = profile.get("window") or {}
    if not (instant(bounds.get("startTime")) <= instant(request.start_time)
            < instant(request.end_time) <= instant(bounds.get("endTime"))):
        raise ValueError("observed_bar_days_prepared_window_mismatch")


async def bind_prepared(request, manifest, reader, *, params, read_options=None):
    policy = policy_for_request(request)
    if policy is None:
        return manifest
    from ati_shared_sdk.common.market_data.references import encode_reference_locator
    zone = ZoneInfo(policy["timezone"])
    key = f"{request.symbols[0]}|{request.timeframe}"
    versions, hashes = manifest.get("sourceDatasetVersions", {}), manifest.get("sourceManifestHashes", {})
    if not versions.get(key) or not hashes.get(key):
        raise ValueError("observed_bar_days_primary_source_missing")
    dates = set()
    async for batch in reader.iter_timestamp_batches(encode_reference_locator(manifest),
            symbol=request.symbols[0], timeframe=request.timeframe,
            start=request.start_time, end=request.end_time,
            source_version=versions[key], source_manifest=hashes[key], **(read_options or {})):
        for value in batch:
            moment = instant(value)
            if request.start_time <= moment < request.end_time:
                dates.add(moment.astimezone(zone).date().isoformat())
    if not dates:
        raise ValueError("observed_bar_days_no_primary_bars")
    request.execution.noOvernightSessionWindows = strategy_windows(
        policy, request.start_time, request.end_time, request.symbols, params)
    request.execution.researchSessionWindows = accounting_windows(policy, dates, request.start_time, request.end_time)
    request.execution.noOvernightSessionProfile = {"schemaVersion": POLICY_VERSION,
        "source": "OBSERVED_PINNED_PRIMARY_BAR_DATES", "policy": policy,
        "window": {"startTime": request.start_time.isoformat(), "endTime": request.end_time.isoformat()},
        "sourceDatasetVersions": dict(versions), "sourceManifestHashes": dict(hashes)}
    return {**manifest, "observedBarDayPolicyHash": binding_hash(request)}
