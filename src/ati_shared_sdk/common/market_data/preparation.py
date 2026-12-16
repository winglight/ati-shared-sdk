"""Prepare Studio market-data Redis references before worker dispatch."""

from __future__ import annotations

import asyncio
import hashlib
import json
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from ati_shared_sdk.common.history_requirements import (
    HistoryCoveragePlanner,
    HistoryCoverageReport,
    HistoryRequirement,
)
from ati_shared_sdk.common.market_data.references import StudioMarketDataReferenceReader, decode_reference_locator, encode_reference_locator, validate_reference_historical_model
from ati_shared_sdk.common.market_data.research_coverage import BAR_COVERAGE_POLICY, timeframe_step, validate_source_bar_coverage
from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
from ati_shared_sdk.common.market_data.historical_bar_model import historical_model_identity, is_historical_bar_model, normalize_historical_bar_model

from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
from ati_shared_sdk.common.market_data.preparation_progress import PreparationProgress, observe_preparation, preparation_step, notify_preparation, prepared_manifest_total_rows
from ati_shared_sdk.common.market_data.history_execution import HISTORY_EXECUTION_VERSION, execution_start, first_ready_history_index
from ati_shared_sdk.common.market_data.session_calendar import (
    CALENDAR_CATALOG_FIELDS, FROZEN_CALENDAR_CATALOG_IDENTITIES, calendar_session_window,
)
from ati_shared_sdk.common.market_data.source_identity_policy import request_source_identity_policy, record_source_observation


_WORKFLOW_HISTORY_PREPARE_MAX_ATTEMPTS = 5
SIMULATION_HISTORY_PREPARATION_VERSION = HISTORY_EXECUTION_VERSION
_CALENDAR_SOURCE_IDENTITY_FIELDS = (
    "instrumentId", "calendar", "sessionProfile", "session", "timezone",
    "calendarVersion", "calendarEvidenceHash", "calendarEvidenceBounds", "calendarEvidenceSources",
)


def request_historical_bar_model(request: Any) -> dict[str, Any]:
    """Validate explicit research provenance before consuming a modeled clock.

    The locator is not authorization: old strict references cannot be upgraded
    with a request flag, and a modeled reference cannot be consumed as strict.
    Arrow attestation authentication remains with the shared reference owner.
    """
    model = normalize_historical_bar_model(getattr(request, "historical_bar_model", None))
    execution = getattr(request, "execution", None)
    embedded = normalize_historical_bar_model(getattr(execution, "historicalBarModel", None))
    if model != embedded:
        raise ValueError("historical_bar_model_request_binding_mismatch")
    if is_historical_bar_model(model):
        from ati_shared_sdk.common.market_data.preparation_policy import research_child_run_identity
        strategy_inputs = getattr(getattr(request, "parameters", None), "strategy_inputs", {})
        if set(strategy_inputs) - {"parameters"}:
            raise ValueError("historical_bar_model_source_input_override_forbidden")
        if (getattr(request, "mode", None) != "backtest"
                or getattr(request, "spec_source", None) != "research_artifact"
                or research_child_run_identity(request) is None
                or getattr(execution, "researchDataWindow", None) is None
                or getattr(getattr(request, "data_source", None), "type", None) == "uploaded_dataset"
                or getattr(execution, "researchValidationScope", None) != "DEVELOPMENT"
                or (getattr(request, "worker_context", None) or {}).get("researchStage")
                    not in {"SEMANTIC_SMOKE", "DEVELOPMENT_SCREEN"}):
            raise ValueError("historical_bar_model_requires_owned_development_research")
    resolved = request_historical_source_evidence(request)
    locator = getattr(request, "market_data_snapshot_locator", None)
    if locator and is_historical_bar_model(model):
        validate_reference_historical_model(locator, historical_bar_model=model, resolved_evidence=resolved)
    return model


def request_historical_source_evidence(request: Any) -> dict[str, Any] | None:
    """Consume only the internal frozen request envelope, never locator metadata.

    The server bridge must establish owned run/plan provenance before constructing
    this request. Hash validation provides integrity, not authorization by itself.
    """
    from copy import deepcopy
    from ati_shared_sdk.common.market_data.historical_bar_model import historical_source_evidence, historical_timestamp
    model = normalize_historical_bar_model(getattr(request, "historical_bar_model", None))
    record = getattr(request, "historical_source_evidence", None)
    authority = getattr(request, "historical_evidence_authority", None)
    dynamic = model.get("sourceEvidenceId", "").startswith("hbe-")
    if not dynamic:
        if record is not None or authority is not None:
            raise ValueError("historical_evidence_unexpected_internal_envelope")
        return None
    if not isinstance(record, dict) or not isinstance(authority, dict):
        raise ValueError("historical_evidence_trusted_request_envelope_required")
    if any(not isinstance(authority.get(key), str) or not authority[key].strip()
           for key in ("tenantId", "userId", "projectId", "branchId", "bindingId")):
        raise ValueError("historical_evidence_owned_request_mismatch")
    historical_source_evidence(model, resolved_evidence=record)
    context = getattr(request, "worker_context", None) or {}
    if (any(record.get(k) != authority.get(k) for k in ("tenantId", "projectId", "bindingId"))
            or context.get("__cloudTenantId__") != authority.get("tenantId")
            or context.get("__cloudUserId__") != authority.get("userId")
            or context.get("__cloudAuditId__") != authority.get("projectId")
            or context.get("__cloudAuditBranchId__") != authority.get("branchId")
            or record["sourceIdentity"] != {k: authority.get(k) for k in
                ("sourceDatasetVersions", "sourceManifestHashes")}):
        raise ValueError("historical_evidence_owned_request_mismatch")
    if not (historical_timestamp(record["startTime"]) <= historical_timestamp(authority["inputStartTime"])
            < historical_timestamp(authority["inputEndTime"]) <= historical_timestamp(record["endTime"])):
        raise ValueError("historical_evidence_authorized_window_mismatch")
    lower, upper = map(historical_timestamp, (authority["inputStartTime"], authority["inputEndTime"]))
    if not lower <= historical_timestamp(request.start_time) < historical_timestamp(request.end_time) <= upper:
        raise ValueError("historical_evidence_request_window_mismatch")
    data_window = getattr(getattr(request, "execution", None), "researchDataWindow", None)
    if (not isinstance(data_window, dict) or not lower <= historical_timestamp(data_window.get("startTime"))
            < historical_timestamp(data_window.get("endTime")) <= upper):
        raise ValueError("historical_evidence_request_window_mismatch")
    return deepcopy(record)


def request_historical_evidence_authority(request: Any) -> dict[str, Any] | None:
    from copy import deepcopy
    request_historical_source_evidence(request)
    return deepcopy(getattr(request, "historical_evidence_authority", None))


def _validate_historical_manifest(manifest: Mapping[str, Any], model: Any, resolved_evidence: Any = None) -> None:
    # The reference owner alone defines attestation/source binding validation.
    validate_reference_historical_model(encode_reference_locator(manifest), historical_bar_model=model, resolved_evidence=resolved_evidence)


def _historical_read_options(model: Any, resolved_evidence: Any = None) -> dict[str, Any]:
    value = normalize_historical_bar_model(model)
    return ({"historical_bar_model": value, **({"resolved_evidence": resolved_evidence}
            if resolved_evidence is not None else {})} if is_historical_bar_model(value) else {})


class HistoricalWarmupInsufficient(ValueError):
    """Actual causal history cannot satisfy the frozen evaluation boundary."""

    status_message = (
        "Historical warmup is insufficient at the selected start. "
        "Choose a later start with enough prior bars and same-clock samples."
    )


class HistoricalWarmupNeverReady(HistoricalWarmupInsufficient):
    status_message = (
        "Historical warmup is insufficient within the requested window. "
        "Extend the window or use a source with enough prior bars and same-clock samples."
    )


class HistoricalReplayCoverageInsufficient(ValueError):
    """The current replay batch never reaches its typed history requirement."""


def _request_no_overnight_params(request: Any) -> list[dict[str, Any]]:
    """Match native risk switches without requiring calendars for legacy requests."""
    from ati_shared_sdk.common.session_risk import no_overnight_rule_params

    from ati_shared_sdk.common.strategy_execution import StrategySessionClose
    close = getattr(getattr(request, "execution", None), "strategySessionClose", None)
    source_params = ([StrategySessionClose.model_validate(close).model_dump()]
                     if close is not None else [])
    risk = getattr(request, "risk", None)
    if risk is not None and not getattr(risk, "enabled", False):
        return source_params
    workflow = getattr(request, "workflow_snapshot", None)
    runtime = getattr(workflow, "runtime_specs", None)
    specs = [getattr(runtime, "risk_spec", None)]
    specs.append(getattr(request, 'account_risk_spec', None))
    if risk is not None:
        specs.append(getattr(risk, "spec", None))
    else:
        task = getattr(request, "task_template_snapshot", None)
        if isinstance(task, Mapping):
            specs.append(task.get("riskSpec"))
        template = getattr(request, "template", None)
        sweep = getattr(template, "parameter_sweep", None)
        candidates = sweep.get("candidates") if isinstance(sweep, Mapping) else None
        base = getattr(runtime, "risk_spec", None)
        def merged(base, patch):
            result = dict(base) if isinstance(base, Mapping) else {}
            for key, value in patch.items():
                result[key] = merged(result.get(key), value) if isinstance(value, Mapping) else value
            return result
        for candidate in candidates if isinstance(candidates, list) else []:
            overrides = candidate.get("runtimeSpecOverrides") if isinstance(candidate, Mapping) else None
            patch = overrides.get("riskSpec") if isinstance(overrides, Mapping) else None
            if isinstance(patch, Mapping):
                specs.append(merged(base, patch))
    return source_params + [params for spec in specs if isinstance(spec, Mapping)
            if (params := no_overnight_rule_params(spec)) is not None]


def request_uses_no_overnight_risk(request: Any) -> bool:
    return bool(_request_no_overnight_params(request))


def request_requires_session_calendar(request: Any) -> bool:
    """Source/session evidence is required even when a Study allows overnight."""
    from ati_shared_sdk.common.market_data.observed_bar_sessions import policy_for_request
    if policy_for_request(request) is not None:
        return False
    limits = getattr(getattr(request, 'execution', None), 'hardLimits', None)
    study = (getattr(request, 'worker_context', None) or {}).get('__cloudStudyOperationId__')
    return any(params.get('fixedSession') is None for params in _request_no_overnight_params(request)) or bool(
        study and isinstance(limits, Mapping) and limits.get('overnightAllowed') is True)


def _request_allows_missing_bars(request: Any) -> bool:
    """Honor the existing explicit option only for ordinary native backtests."""
    from ati_shared_sdk.common.market_data.preparation_policy import is_native_backtest
    from ati_shared_sdk.common.market_data.registered_read_tail import ordinary_bound_read

    return (is_native_backtest(request)
        and ordinary_bound_read(request)
        and request.spec_source != "research_artifact" and request.audit_id is None
        and "unified-research" not in request.tags
        and getattr(request.execution, "researchDatasetRoles", None) is None
        and request.data_source.type != "uploaded_dataset"
        and request.data_source.require_complete_coverage is False)


def _validate_calendar_coverage_option(request: Any, profile: Mapping[str, Any]) -> bool:
    # Historical per-run switches no longer override the shared 0.5% threshold.
    return False


def _request_liquidation_offsets(request: Any) -> list[float]:
    return [params["forceCloseBeforeCloseMinutes"] for params in _request_no_overnight_params(request)]


def _validate_no_overnight_coverage(
    row: Mapping[str, Any], offsets: Sequence[float], *, allow_missing_bars: bool = False,
) -> None:
    """Use the same exact 0.5% rule, including gaps near session close."""
    from ati_shared_sdk.common.historical_runtime.bar_coverage import validate_bar_coverage
    validate_bar_coverage(row)


def no_overnight_market_session(request: Any, *, default: str | None = None) -> str:
    """Resolve an explicit selection; a research RTH calendar never implies ETH."""
    execution = request.execution
    explicit = getattr(execution, "marketSession", None)
    workflow = getattr(request, "workflow_snapshot", None)
    profile = getattr(workflow, "execution_profile", None)
    targets = getattr(profile, "subscription_targets", ()) or ()
    frozen_profile = getattr(execution, "noOvernightSessionProfile", None)
    frozen_session = frozen_profile.get("session") if isinstance(frozen_profile, Mapping) else None
    selected = {str(value).strip().upper() for value in (explicit, frozen_session) if value}
    for target in targets:
        if (getattr(target, "stream", "bars") != "bars"
                or str(getattr(target, "symbol", "")).strip().upper() not in request.symbols
                or _dataset_key("", getattr(target, "timeframe", None) or request.timeframe)[1] != _dataset_key("", request.timeframe)[1]):
            continue
        metadata = getattr(target, "metadata", None)
        if isinstance(metadata, Mapping) and metadata.get("session"):
            selected.add(str(metadata["session"]).strip().upper())
    if not selected and default is not None:
        selected.add(default)
    if len(selected) != 1:
        raise ValueError("no_overnight_session_selection_missing_or_conflicting: select an explicit RTH or ETH market session")
    session = selected.pop()
    if session not in {"RTH", "ETH"}:
        raise ValueError(f"no_overnight_session_unsupported: authoritative {session} calendar is unavailable")
    return session


async def prepare_no_overnight_calendar(
    query_client: Any, datasets: Sequence[tuple[str, str]], *,
    start: datetime, end: datetime, session: str, timezone_name: str,
    source_result: Mapping[str, Any] | None = None,
    registered_tail: Any = None,
    liquidation_offsets: Sequence[float] = (1,),
    source_bindings: Mapping[str, Mapping[str, str]] | None = None,
    allow_missing_bars: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Freeze every expected session using the existing exact-coverage service.

    complete_market_sessions alone drops a whole day when its final bar is
    missing. The existing coverage API retains that day and its diagnostics.
    A partly observed session still requires a continuous liquidation tail;
    only an explicitly waived, certified whole zero-bar session is exempt.
    Frozen research admission and earlier-gap policy remain unchanged.
    """
    from ati_shared_sdk.common.session_risk import SessionCalendar

    if session not in {"RTH", "ETH"}:
        raise ValueError(f"no_overnight_session_unsupported: authoritative {session} calendar is unavailable")
    keys = {f"{symbol}|{timeframe}" for symbol, timeframe in datasets}
    if not keys:
        raise ValueError("no_overnight_calendar_missing: no execution datasets")
    from ati_shared_sdk.common.market_data.registered_read_tail import RegisteredEmptyTail, instant
    if registered_tail is not None and (
            not isinstance(registered_tail, RegisteredEmptyTail)
            or keys != {registered_tail.dataset_key}
            or instant(registered_tail.logical_start) != instant(start)
            or instant(registered_tail.logical_end_exclusive) != instant(end)):
        raise ValueError("registered_empty_tail_calendar_plan_mismatch")
    coverage_end = instant(registered_tail.read_end_exclusive) if registered_tail else end
    if not start < coverage_end <= end:
        raise ValueError("registered_empty_tail_invalid_coverage_end")
    if source_result is None:
        loader = getattr(query_client, "market_session_coverage", None)
        if not callable(loader):
            raise ValueError("no_overnight_calendar_unavailable: exact expected-session coverage is required")
        source_result = await loader(datasets, start=start, end=coverage_end, session=session,
                                     timezone_name=timezone_name,
                                     **({"source_bindings": source_bindings} if source_bindings else {}))
    raw = source_result.get("coverage")
    selected = [row for row in raw if isinstance(row, Mapping) and row.get("datasetKey") in keys] if isinstance(raw, list) else []
    if session == "ETH" and any(row.get("coverageRole") == "HIGHER_CONTEXT" for row in selected):
        raise ValueError("no_overnight_calendar_source_proof_invalid: execution session evidence is required")
    evidence = validate_source_bar_coverage(selected, policy=BAR_COVERAGE_POLICY, start=start, end=coverage_end,
        allow_missing_bars=allow_missing_bars)
    if {row["datasetKey"] for row in evidence} != keys:
        raise ValueError("no_overnight_calendar_missing: execution dataset coverage is incomplete")
    windows = []
    for row in evidence:
        if row.get("session") != session or row.get("timezone") != timezone_name:
            raise ValueError("no_overnight_calendar_profile_mismatch: selected session differs from source evidence")
        if not row.get("datasetVersion") or not row.get("manifestHash") or not row.get("sessionProfile"):
            raise ValueError("no_overnight_calendar_source_identity_missing")
        _validate_no_overnight_coverage(row, liquidation_offsets, allow_missing_bars=allow_missing_bars)
        rows = [calendar_session_window(value)
                | {"symbol": row["symbol"], "session": session} for value in row["sessions"]]
        SessionCalendar(rows, symbol=row["symbol"])
        windows.extend(rows)
    return windows, {
        "schemaVersion": "no-overnight-session-calendar.v1", "session": session,
        "timezones": {row["symbol"]: row["timezone"] for row in evidence}, "source": "studio-market-data.exact-session-coverage",
        "window": {"startTime": start.isoformat(), "endTime": end.isoformat()},
        "coverage": evidence,
        **({"requireCompleteCoverage": False} if allow_missing_bars else {}),
    }


def _no_overnight_calendar_hash(execution: Any) -> str:
    payload = {"windows": getattr(execution, "noOvernightSessionWindows", None),
               "profile": getattr(execution, "noOvernightSessionProfile", None)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_request_no_overnight_calendar(request: Any) -> None:
    """Verify persisted recovery evidence without HTTP or preparing new bars.

    The authoritative preparation binds this exact calendar to its locator.
    An uploaded or pre-existing locator cannot acquire that proof merely by
    supplying lookalike execution windows in a later request.
    """
    from ati_shared_sdk.common.market_data.observed_bar_sessions import policy_for_request, validate_prepared
    if policy_for_request(request) is not None:
        validate_prepared(request, decode_reference_locator(request.market_data_snapshot_locator))
        return
    if not request_requires_session_calendar(request):
        return
    from ati_shared_sdk.common.session_risk import SessionCalendar

    session = no_overnight_market_session(request)
    locator = getattr(request, "market_data_snapshot_locator", None)
    profile = getattr(request.execution, "noOvernightSessionProfile", None)
    if not locator or not isinstance(profile, Mapping):
        raise ValueError("no_overnight_calendar_source_proof_missing: prepared historical source evidence is required")
    manifest = decode_reference_locator(locator)
    if manifest.get("noOvernightSessionCalendarHash") != _no_overnight_calendar_hash(request.execution):
        raise ValueError("no_overnight_calendar_binding_mismatch: frozen calendar does not match its prepared locator")
    if (profile.get("schemaVersion") != "no-overnight-session-calendar.v1"
            or profile.get("source") != "studio-market-data.exact-session-coverage"
            or profile.get("session") != session):
        raise ValueError("no_overnight_calendar_source_proof_invalid")
    from ati_shared_sdk.common.market_data.session_calendar import canonical_calendar
    canonical_calendar(profile)
    allow_missing_bars = _validate_calendar_coverage_option(request, profile)
    window = profile.get("window") or {}
    lower, upper = (_research_window_timestamp(window.get(field)) for field in ("startTime", "endTime"))
    if not lower <= request.start_time < request.end_time <= upper:
        raise ValueError("no_overnight_frozen_window_mismatch")
    evidence = profile.get("coverage")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("no_overnight_calendar_source_proof_missing")
    # Validate the frozen counts, expected grids and missing ranges as well as
    # the locator/window hash. This is structural defense, not authentication.
    for item in evidence:
        own_window = item.get("window") if isinstance(item, Mapping) else None
        if not isinstance(own_window, Mapping):
            raise ValueError("no_overnight_calendar_source_proof_invalid")
        validate_source_bar_coverage([item], policy=BAR_COVERAGE_POLICY,
            start=own_window.get("startTime"), end=own_window.get("endTime"),
            allow_missing_bars=allow_missing_bars)
    by_key = {row.get("datasetKey"): row for row in evidence if isinstance(row, Mapping)}
    for symbol in request.symbols:
        key = "|".join(_dataset_key(symbol, request.timeframe))
        row = by_key.get(key)
        if not isinstance(row, Mapping) or row.get("session") != session:
            raise ValueError(f"no_overnight_calendar_coverage_incomplete: {key} "
                             "reason=DATASET_OR_SESSION_MISSING")
        _validate_no_overnight_coverage(row, _request_liquidation_offsets(request),
                                      allow_missing_bars=allow_missing_bars)
        SessionCalendar(request.execution.noOvernightSessionWindows, symbol=symbol)
        windows = {item.get("date"): item for item in request.execution.noOvernightSessionWindows
                   if isinstance(item, Mapping) and item.get("symbol") == symbol}
        sessions = row.get("sessions")
        if not isinstance(sessions, list) or set(windows) != {item.get("date") for item in sessions}:
            raise ValueError(f"no_overnight_calendar_coverage_windows_mismatch: {key}")
        for item in sessions:
            if ((session == "ETH" and windows[item["date"]].get("session") != session)
                    or calendar_session_window(windows[item["date"]]) != calendar_session_window(item)):
                raise ValueError(f"no_overnight_calendar_coverage_windows_mismatch: {key}")


def _set_study_simulation_sessions(request):
    # Derive only after authenticating the exchange liquidation calendar,
    # whether preparing new references or adopting a persisted reference.
    limits = getattr(request.execution, 'hardLimits', None)
    if ((getattr(request, 'account_risk_spec', None) is not None
         or isinstance(limits, Mapping) and limits.get('overnightAllowed') is True)
            and (getattr(request, 'worker_context', None) or {}).get('__cloudStudyOperationId__')):
        request.execution.researchSessionWindows = [
            calendar_session_window(row)
            for row in request.execution.noOvernightSessionWindows if row['symbol'] == request.symbols[0]]


class HistoricalMarketDataPipeline:
    def prepare_rust_studio_arrow(self, request: Any, sources, *, final_labels):
        from ati_shared_sdk.common.market_data.references import freeze_native_redis_bar_reads
        from ati_shared_sdk.common.market_data.warmup_prefix import request_prefixes
        from ati_shared_sdk.common.rust_historical import PreparedArrowReplay

        locator = request.market_data_snapshot_locator
        manifest = decode_reference_locator(locator)
        if (is_historical_bar_model(request_historical_bar_model(request))
                or request_prefixes(request, manifest=manifest)
                or getattr(request.execution, "dailyExecutionClock", None) is not None):
            return None
        if getattr(request.execution, "researchDataWindow", None) is not None:
            validate_request_research_data_window(request)
        bindings = getattr(request, "market_data_source_bindings", None)
        _validate_bound_source_manifest(manifest, bindings)
        try:
            reads = freeze_native_redis_bar_reads(locator, sources=sources, end=request.end_time,
                                                  bindings=bindings, final_labels=final_labels)
        except (ValueError, KeyError, TypeError):
            # Older prepared references can still use the existing typed stream.
            return None
        if any(not source["chunks"] for source in reads):
            return None
        return PreparedArrowReplay(
            sources=reads,
            payloads=lambda: self._cache_reader.iter_prepared_arrow(reads),
            renew=lambda: self._cache_reader.renew_prepared_arrow(reads),
            ttl_seconds=self._cache_reader.prepared_payload_ttl_seconds,
        )

    async def iter_rust_studio_bars(self, request: Any, symbol: str, timeframe: str, *, columnar: bool = True,
                                   final_label: datetime | None = None):
        """Stream the existing prepared source, including its frozen warmup prefix."""
        from ati_shared_sdk.common.market_data.warmup_prefix import FIELD as WARMUP_FIELD, read_prefix, request_prefixes

        locator = request.market_data_snapshot_locator
        if getattr(getattr(request, "execution", None), "researchDataWindow", None) is not None:
            validate_request_research_data_window(request)
        manifest = decode_reference_locator(locator)
        key = f"{symbol}|{timeframe}"
        required_maps = ("datasetStartTimes", "datasetEndTimes", "sourceDatasetVersions", "sourceManifestHashes")
        if (manifest.get("referencePreparationComplete") is not True
                or manifest.get("sourceIdentityPinned") is not True
                or manifest.get("endExclusive") is not True
                or not all((manifest.get(field) or {}).get(key) for field in required_maps)
                or (manifest.get("datasetEndExclusive") or {}).get(key, True) is not True):
            raise ValueError("RUST_STUDIO_PINNED_END_EXCLUSIVE_SOURCE_REQUIRED")

        def clock(value):
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))

        start = max(clock(manifest["startTime"]), clock(manifest["datasetStartTimes"][key]))
        # The ordinary worker includes a bar on the requested final label
        # when that label is inside the source's half-open coverage.
        end = min((request.end_time if final_label is None else final_label) + timedelta(microseconds=1), clock(manifest["endTime"]),
                  clock(manifest["datasetEndTimes"][key]))
        _validate_bound_source_manifest(manifest, getattr(request, "market_data_source_bindings", None))
        version, checksum = manifest["sourceDatasetVersions"][key], manifest["sourceManifestHashes"][key]
        count = sum(reference["rowCount"] for reference in manifest["references"] if reference["datasetKey"] == key)
        if count != (manifest.get("datasetRowCounts") or {}).get(key):
            raise ValueError("RUST_STUDIO_REFERENCE_COUNT_MISMATCH")
        daily_clock = getattr(getattr(request, "execution", None), "dailyExecutionClock", None)
        if daily_clock is not None and (symbol, timeframe) != (request.symbols[0], request.timeframe):
            daily_clock = None
        owner_ref = daily_clock.get("ownerRef") if isinstance(daily_clock, Mapping) else getattr(daily_clock, "ownerRef", None)
        if key in request_prefixes(request, manifest=manifest):
            prefix = manifest[WARMUP_FIELD][key]
            if start <= clock(prefix["firstEvaluationTime"]) < end:
                yield await read_prefix(self._cache_reader, key, prefix)
        async for batch in self._cache_reader.iter_bar_batches(
            locator, symbol=symbol, timeframe=timeframe, start=start, end=end,
            source_version=version, source_manifest=checksum, columnar=columnar and daily_clock is None,
            **({"daily_clock_owner_ref": owner_ref} if daily_clock is not None else {}),
            **_historical_read_options(request_historical_bar_model(request), request_historical_source_evidence(request)),
        ):
            yield batch

    async def iter_replay_timestamps(self, request: Any):
        """Index replay windows without decoding the complete OHLC dataset."""
        model = request_historical_bar_model(request)
        resolved_evidence = request_historical_source_evidence(request)
        manifest = decode_reference_locator(request.market_data_snapshot_locator)
        key = f"{request.symbols[0]}|{request.timeframe}"
        upper = datetime.fromisoformat(str(manifest["endTime"]).replace("Z", "+00:00"))
        upper = min(request.end_time, upper)
        dataset_end = (manifest.get("datasetEndTimes") or {}).get(key)
        if dataset_end is not None:
            upper = min(upper, datetime.fromisoformat(str(dataset_end).replace("Z", "+00:00")))
        from ati_shared_sdk.common.market_data.input_sessions import request_input_session_contract, filter_source_input_bars
        bound = request_input_session_contract(request) is not None
        iterator = self._cache_reader.iter_session_timing_batches if bound else self._cache_reader.iter_timestamp_batches
        async for batch in iterator(
            request.market_data_snapshot_locator,
            symbol=request.symbols[0], timeframe=request.timeframe,
            start=execution_start(request), end=upper,
            source_version=(manifest.get("sourceDatasetVersions") or {}).get(key),
            source_manifest=(manifest.get("sourceManifestHashes") or {}).get(key),
            **_historical_read_options(model, resolved_evidence),
        ):
            selected = filter_source_input_bars(request, batch if bound else [{"timestamp": stamp} for stamp in batch],
                symbol=request.symbols[0], timeframe=request.timeframe)
            if selected:
                yield [row["timestamp"] for row in selected]
        # The timestamp iterator is end-exclusive; ordinary historical requests
        # and legacy frozen references can include a bar at their final label.
        if not bound and getattr(request.execution, "researchSessionWindows", None) is None:
            final = await self._cache_reader.read_bars(request.market_data_snapshot_locator,
                symbol=request.symbols[0], timeframe=request.timeframe, start=upper, end=upper,
                **_historical_read_options(model, resolved_evidence))
            from ati_shared_sdk.common.market_data.input_sessions import filter_source_input_bars
            final = filter_source_input_bars(request, final, symbol=request.symbols[0], timeframe=request.timeframe)
            if final:
                yield [row["timestamp"] for row in final]

    def __init__(
        self,
        *,
        query_client: StudioMarketDataQueryClient,
        cache_reader: StudioMarketDataReferenceReader,
    ) -> None:
        self._query_client = query_client
        self._cache_reader = cache_reader
        self._preparation_lock = asyncio.Lock()
        self._active_preparations: dict[tuple[Any, ...], asyncio.Task[dict[str, Any]]] = {}

    def _finish_preparation(self, key: tuple[Any, ...], task: asyncio.Task[dict[str, Any]]) -> None:
        # Done callbacks run synchronously on the same event loop as prepare's
        # lock-protected map updates. No await may separate the identity check
        # from removal: a completed generation must never remove its successor.
        if self._active_preparations.get(key) is task:
            self._active_preparations.pop(key, None)
        # Every waiter may have gone away before this task failed. Retrieving
        # its exception prevents an unobserved-task warning without changing
        # the result/exception that any remaining waiter receives.
        if not task.cancelled():
            task.exception()

    async def revalidate_no_overnight_calendar(self, request: Any) -> None:
        """Authenticate supplied locators against the source service before dispatch.

        A locator hash is an integrity check, not a signature. Coordinator
        ingress must compare calendar claims with independent source evidence;
        workers consume the verified persisted request without HTTP.
        """
        from ati_shared_sdk.common.market_data.observed_bar_sessions import policy_for_request
        if policy_for_request(request) is not None:
            validate_request_no_overnight_calendar(request)
            return
        if not request_requires_session_calendar(request):
            return
        validate_request_no_overnight_calendar(request)
        allow_missing_bars = _validate_calendar_coverage_option(request, request.execution.noOvernightSessionProfile)
        from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile

        manifest = decode_reference_locator(request.market_data_snapshot_locator)
        session = no_overnight_market_session(request)
        supplied = request.execution.noOvernightSessionWindows
        from ati_shared_sdk.common.market_data.registered_read_tail import registered_empty_tail_plan, instant
        datasets = [_dataset_key(symbol, request.timeframe) for symbol in dict.fromkeys(request.symbols)]
        starts = {tuple(key.split("|")): instant(value)
                  for key, value in (manifest.get("datasetStartTimes") or {}).items()}
        tail_plan = await registered_empty_tail_plan(self._query_client, request, datasets,
            starts, {}, getattr(request, "market_data_source_bindings", None))
        if (manifest.get("registeredEmptyTailProofs") or {}) != {
                "|".join(dataset): proof.evidence() for dataset, proof in tail_plan.items()}:
            raise ValueError("registered_empty_tail_prepared_proof_mismatch")
        for symbol in dict.fromkeys(request.symbols):
            dataset = _dataset_key(symbol, request.timeframe)
            key = "|".join(dataset)
            source_profile = (manifest.get("datasetProfiles") or {}).get(key)
            if not isinstance(source_profile, Mapping):
                raise ValueError(f"no_overnight_calendar_source_profile_missing: {key}")
            profile = exact_session_profile(str(source_profile.get("calendar") or ""), session,
                str(source_profile.get("instrumentId") or ""), dataset[1])
            exclusive = bool((manifest.get("datasetEndExclusive") or {}).get(key))
            exclusive = exclusive or getattr(request.execution, "researchSessionWindows", None) is not None
            end = request.end_time if exclusive or dataset in tail_plan else request.end_time + timedelta(microseconds=1)
            rows, provenance = await prepare_no_overnight_calendar(self._query_client, [dataset],
                start=request.start_time, end=end, session=session, timezone_name=profile.timezone,
                liquidation_offsets=_request_liquidation_offsets(request),
                source_bindings=getattr(request, "market_data_source_bindings", None),
                registered_tail=tail_plan.get(dataset),
                allow_missing_bars=allow_missing_bars)
            for row in provenance["coverage"]:
                claimed = next((item for item in request.execution.noOvernightSessionProfile["coverage"]
                                if item.get("datasetKey") == key), {})
                if any(claimed.get(field) != row.get(field) for field in _CALENDAR_SOURCE_IDENTITY_FIELDS):
                    raise ValueError(f"no_overnight_authoritative_profile_mismatch: {key}")
            # Compare actual exchange windows, never caller-provided counts or
            # a hash the caller could recompute together with those windows.
            def in_requested_window(row):
                if dataset[1] == "1d":
                    # Daily datasets are selected by their provider labels,
                    # which may precede the exchange opening instant.
                    return request.start_time <= _research_window_timestamp(row.get("startTime")) < end
                return (_research_window_timestamp(row.get("sessionClose")) > request.start_time
                        and _research_window_timestamp(row.get("sessionOpen")) < end)
            relevant = [row for row in supplied if row.get("symbol") == symbol and in_requested_window(row)]
            def normalized(items):
                return sorted(json.dumps({**calendar_session_window(row),
                                          "symbol": row.get("symbol"), "session": row.get("session")},
                                         sort_keys=True) for row in items)
            if normalized(relevant) != normalized(rows):
                raise ValueError(f"no_overnight_authoritative_calendar_mismatch: {key}")
        _set_study_simulation_sessions(request)

    async def prepare(
        self,
        request: Any,
        datasets: Sequence[tuple[str, str]],
        *,
        require_complete_coverage: bool,
        owner_id: str | None = None,
        dataset_start_times: Mapping[tuple[str, str], datetime] | None = None,
        dataset_end_times: Mapping[tuple[str, str], datetime] | None = None,
        dataset_end_exclusive: Mapping[tuple[str, str], bool] | None = None,
        history_requirements: Mapping[tuple[str, str], HistoryRequirement] | None = None,
        allow_leading_warmup: bool = False,
        rust_input: bool = False,
        prior_cash_poc_source: tuple[str, str] | None = None,
    ) -> str:
        historical_model = request_historical_bar_model(request)
        resolved_evidence = request_historical_source_evidence(request)
        historical_evidence_authority = request_historical_evidence_authority(request)
        no_overnight = request_requires_session_calendar(request)
        no_overnight_session = no_overnight_market_session(request) if no_overnight else None
        source_policy = request_source_identity_policy(request)
        source_bindings = validate_request_source_bindings(request)
        pinned_read = rust_input or getattr(request, "market_data_pinned_read", False) is True
        # Original Audit legacy catalog pins require stable source files, NOT
        # a different inclusive/exclusive read clock or a registered route.
        legacy_catalog_pin = getattr(getattr(request, "execution", None), "legacyCatalogSourcePin", None)
        if legacy_catalog_pin is not None and (
                not isinstance(legacy_catalog_pin, Mapping)
                or legacy_catalog_pin.get("schemaVersion") != "original-audit-legacy-catalog-source-pin.v1"):
            raise ValueError("legacy_catalog_source_pin_unsupported_pin")
        adjustment_view = _explicit_adjustment_view(request)
        validate_request_market_data_adjustment(request)
        research_data_window = validate_request_research_data_window(request)
        # Frozen research admission and pinned ML reads keep their exact boundary.
        allow_leading_warmup = (allow_leading_warmup and research_data_window is None and not pinned_read
            and getattr(getattr(request, "execution", None), "researchSessionWindows", None) is None)
        unique = list(
            dict.fromkeys(
                _dataset_key(str(symbol), str(timeframe))
                for symbol, timeframe in datasets
            )
        )
        if set(source_bindings) - {"|".join(d) for d in unique}:
            raise ValueError("market_data_source_binding_dataset_not_used")
        daily_contract = getattr(getattr(request,"execution",None),"dailyExecutionClock",None)
        if hasattr(daily_contract,"model_dump"):
            daily_contract = daily_contract.model_dump(by_alias=True)
        daily_clock_owner_ref = None
        if daily_contract is not None:
            if (not isinstance(daily_contract,Mapping) or set(daily_contract) != {"schemaVersion","ownerRef","sourceVersionId"}
                    or daily_contract["schemaVersion"] != "daily-execution-clock.v1" or len(unique) != 1
                    or not isinstance(daily_contract["ownerRef"],str) or not daily_contract["ownerRef"].strip()
                    or unique[0][1] != "1d" or adjustment_view != "raw"
                    or (source_bindings.get("|".join(unique[0])) or {}).get("sourceVersionId") != daily_contract["sourceVersionId"]):
                raise ValueError("daily_clock_execution_source_binding_mismatch")
            daily_clock_owner_ref = daily_contract["ownerRef"]
            pinned_read = True
        original_source_coverage = deepcopy(getattr(request.execution, "researchSourceBarCoverage", None))
        source_coverage = await refresh_request_research_bar_coverage(
            request, self._query_client, datasets=unique)
        native_coverage = None
        if no_overnight:
            # Its actual calendar coverage is certified below; catalog range
            # completeness is not a stricter substitute for the 0.5% threshold.
            require_complete_coverage = False
        native_requested = source_coverage is None
        if native_requested:
            require_complete_coverage = False
        if source_coverage is not None:
            # Exact, window-scoped source evidence supersedes the legacy
            # catalog-boundary boolean only after every required dataset passes.
            require_complete_coverage = False
        normalized_starts: dict[tuple[str, str], datetime] = {}
        for dataset, value in (dataset_start_times or {}).items():
            key = _dataset_key(*dataset)
            normalized_starts[key] = min(normalized_starts.get(key, value), value)
        normalized_ends: dict[tuple[str, str], datetime] = {}
        for dataset, value in (dataset_end_times or {}).items():
            key = _dataset_key(*dataset)
            normalized_ends[key] = max(normalized_ends.get(key, value), value)
        if rust_input and not source_bindings:
            # The ordinary scoring endpoint accepts its final label. Freeze
            # the same interval as a half-open transport window.
            existing_exclusive = dataset_end_exclusive or {}
            for dataset in unique:
                if not existing_exclusive.get(dataset):
                    normalized_ends[dataset] = (
                        normalized_ends.get(dataset, request.end_time) + timedelta(microseconds=1)
                    )
        if research_data_window is not None:
            for dataset in unique:
                normalized_starts[dataset], normalized_ends[dataset] = _bounded_research_read(
                    research_data_window,
                    normalized_starts.get(dataset, request.start_time),
                    normalized_ends.get(dataset, request.end_time),
                )
        context_rows = [row for row in (source_coverage or []) if row.get("coverageRole") == "HIGHER_CONTEXT"]
        context_requirements = (dict(request.execution.researchContextHistoryRequirements) if context_rows else {})
        context_evaluation = request.execution.researchContextEvaluationStartTime if context_rows else None
        context_source_windows = getattr(request.execution, "researchContextSourceWindows", None) if context_rows else None
        context_read_windows = getattr(request.execution, "researchContextReadWindows", None) if context_rows else None
        context_floor = {tuple(row["datasetKey"].split("|")): _history_bar_timestamp(
            {"timestamp": row["contextProof"]["readWindow"]["startTime"]}) for row in context_rows}
        for dataset, floor in context_floor.items():
            if dataset not in unique:
                raise ValueError("prepared context is missing a required workflow dataset")
            estimate = request.start_time - timeframe_step(dataset[1]) * context_requirements["|".join(dataset)]
            lower = max(floor, research_data_window[0]) if research_data_window is not None else floor
            normalized_starts[dataset] = max(min(normalized_starts.get(dataset, request.start_time), estimate), lower)
            if context_read_windows is not None:
                frozen = context_read_windows["|".join(dataset)]
                read_start, read_end = (_history_bar_timestamp({"timestamp": frozen[field]})
                                      for field in ("startTime", "endTime"))
                if research_data_window is not None and not research_data_window[0] <= read_start < read_end <= research_data_window[1]:
                    raise ValueError("context phase read window leaves the authorized research data window")
                normalized_starts[dataset], normalized_ends[dataset] = read_start, read_end
        normalized_requirements: dict[tuple[str, str], HistoryRequirement] = {}
        for dataset, requirement in (history_requirements or {}).items():
            if requirement == HistoryRequirement():
                continue
            key = _dataset_key(*dataset)
            normalized_requirements[key] = normalized_requirements.get(key, HistoryRequirement()).union(
                requirement
            )
        workflow = getattr(request, "workflow_snapshot", None)
        include_regime_source = _workflow_uses_regime_metadata(workflow)
        record_selection_time = _workflow_uses_position_context(workflow)
        microstructure_adapter = getattr(request, "microstructure_adapter", None)
        if microstructure_adapter is not None:
            from ati_shared_sdk.common.market_data.read_semantics import microstructure_projection
            microstructure_projection(microstructure_adapter)
        from ati_shared_sdk.common.market_data.input_sessions import request_input_session_contract, input_session_source_bounds
        input_session_contract = request_input_session_contract(request)
        if input_session_contract is not None:
            allow_leading_warmup = False  # Generic runner preference cannot shift a frozen research boundary.
        input_bounds = input_session_source_bounds(input_session_contract)
        if input_bounds and set(input_bounds) != set(unique):
            raise ValueError("input_session_invalid: prepared dataset set differs from frozen contract")
        for dataset, (lower, upper) in input_bounds.items():
            normalized_starts[dataset] = max(normalized_starts.get(dataset, request.start_time), lower)
            if normalized_ends.get(dataset, request.end_time) > upper:
                raise ValueError("input_session_invalid: requested phase leaves certified source window")
        from ati_shared_sdk.common.market_data.registered_read_tail import registered_empty_tail_plan, registered_source_start_limits, instant
        bound_sources = {}
        registered_starts = await registered_source_start_limits(self._query_client, request, unique,
            source_bindings, sources=bound_sources)
        if registered_starts:
            allow_leading_warmup = False  # A bound run must satisfy history at its unchanged score start.
            for dataset, lower in registered_starts.items():
                normalized_starts[dataset] = max(normalized_starts.get(dataset, request.start_time), lower)
        from ati_shared_sdk.common.market_data.observed_bar_sessions import policy_for_request
        tail_plan = ({} if policy_for_request(request) is not None else
            await registered_empty_tail_plan(self._query_client, request, unique,
                normalized_starts, normalized_ends, source_bindings, sources=bound_sources))
        if tail_plan:
            allow_leading_warmup = False
            for dataset, proof in tail_plan.items():
                normalized_ends[dataset] = instant(proof.read_end_exclusive)
        from ati_shared_sdk.common.market_data.warmup_prefix import request_prefixes
        warmup_bindings = request_prefixes(request)
        if daily_clock_owner_ref is not None and warmup_bindings:
            raise ValueError("daily_clock_cross_source_warmup_unsupported")
        for key in warmup_bindings:
            dataset = tuple(key.split("|"))
            if dataset in unique:
                # The explicit bounded prefix supplies the compiled warmup for this
                # dataset. The scoring source starts at the immutable score boundary.
                normalized_starts[dataset] = request.start_time
        if prior_cash_poc_source is not None:
            if (not rust_input or getattr(request, "market_data_pinned_read", False)
                    or research_data_window is not None or input_session_contract is not None
                    or source_bindings or context_rows or warmup_bindings or tail_plan
                    or is_historical_bar_model(historical_model) or daily_contract is not None
                    or getattr(request.execution, "researchSessionWindows", None) is not None
                    or source_coverage is None
                    or len(unique) != 2 or prior_cash_poc_source != (unique[0][0], "1m")
                    or unique[1] != prior_cash_poc_source):
                prior_cash_poc_source = None
            else:
                # A certified dedicated minute graph needs a complete prior cash
                # session. Other datasets keep their compiled history requirements.
                normalized_requirements.pop(prior_cash_poc_source, None)
                record_selection_time = True
        key = (
            *((("legacyCatalogSourcePin", json.dumps(legacy_catalog_pin, sort_keys=True)),) if legacy_catalog_pin is not None else ()),
            *((("sourceIdentityPolicy", json.dumps(source_policy, sort_keys=True)),) if source_policy is not None else ()),
            *((json.dumps(daily_contract, sort_keys=True),) if daily_contract is not None else ()),
            json.dumps(warmup_bindings, sort_keys=True),
            tuple((dataset, proof.read_end_exclusive) for dataset, proof in sorted(tail_plan.items())),
            tuple(sorted(registered_starts.items())),
            input_session_contract["contentHash"] if input_session_contract else None,
            tuple(unique),
            tuple((dataset, normalized_starts.get(dataset, request.start_time)) for dataset in unique),
            request.end_time,
            tuple((dataset, normalized_ends.get(dataset, request.end_time)) for dataset in unique),
            bool(require_complete_coverage),
            request.start_time,
            allow_leading_warmup,
            prior_cash_poc_source,
            tuple(sorted(normalized_requirements.items())),
            adjustment_view or "qfq_split",
            include_regime_source,
            record_selection_time,
            *((json.dumps(microstructure_adapter, sort_keys=True),) if microstructure_adapter is not None else ()),
            research_data_window,
            json.dumps(source_bindings, sort_keys=True), pinned_read,
            tuple(sorted((dataset_end_exclusive or {}).items())),
            historical_model_identity(historical_model),
            json.dumps({"authority": historical_evidence_authority, "evidence": resolved_evidence},
                       sort_keys=True, separators=(",", ":")) if resolved_evidence is not None else None,
            hashlib.sha256(json.dumps({"rows": context_rows, "requirements": context_requirements,
                                       "evaluation": context_evaluation, "readWindows": context_read_windows},
                                      sort_keys=True).encode()).hexdigest(),
        )
        async with self._preparation_lock:
            task = self._active_preparations.get(key)
            shared = task is not None
            if task is None:
                progress = PreparationProgress()
                task = asyncio.create_task(
                    progress.run(self._prepare_with_history(
                        unique,
                        start_times=normalized_starts,
                        default_start=request.start_time,
                        end=request.end_time,
                        end_times=normalized_ends,
                        dataset_end_exclusive=dataset_end_exclusive,
                        require_complete_coverage=require_complete_coverage,
                        required_coverage_start=request.start_time,
                        required_coverage_end=request.end_time,
                        history_requirements=normalized_requirements,
                        adjustment_view=adjustment_view,
                        research_data_window=research_data_window,
                        source_bindings=source_bindings, pinned_read=pinned_read,
                        source_identity_only_pin=legacy_catalog_pin is not None,
                        historical_bar_model=historical_model, resolved_evidence=resolved_evidence,
                        historical_evidence_authority=historical_evidence_authority,
                        context_rows=context_rows, context_requirements=context_requirements,
                        context_evaluation=context_evaluation, context_read_windows=context_read_windows,
                        include_regime_source=include_regime_source,
                        record_selection_time=record_selection_time,
                        **({"microstructure_adapter":microstructure_adapter} if microstructure_adapter is not None else {}),
                        **({"daily_clock_owner_ref":daily_clock_owner_ref} if daily_clock_owner_ref is not None else {}),
                        input_session_contract=input_session_contract,
                        allow_leading_warmup=allow_leading_warmup,
                        prior_cash_poc_source=prior_cash_poc_source,
                        registered_start_limits=registered_starts,
                        warmup_request=request if warmup_bindings else None,
                        warmup_main_sources=bound_sources,
                    )),
                    name=f"studio-market-data-prepare:{progress.snapshot['preparationId']}",
                )
                task.preparation_progress = progress
                self._active_preparations[key] = task
                task.add_done_callback(lambda completed: self._finish_preparation(key, completed))
        try:
            manifest = await observe_preparation(task, task.preparation_progress, owner_id=owner_id, shared=shared)
        finally:
            if task.done():
                async with self._preparation_lock:
                    if self._active_preparations.get(key) is task:
                        self._active_preparations.pop(key, None)
        task.preparation_progress.snapshot["totalRows"] = prepared_manifest_total_rows(manifest)
        await notify_preparation({**task.preparation_progress.snapshot,
            "nativeRunId": owner_id, "sharedPreparation": False, "waitReason": "request_validation",
            "phase": "validating_prepared_request", "lastProgressAt": datetime.now(UTC).isoformat()})
        _validate_manifest_adjustment_view(manifest, adjustment_view)
        _validate_bound_source_manifest(manifest, source_bindings)
        _validate_historical_manifest(manifest, historical_model, resolved_evidence)
        if daily_clock_owner_ref is not None:
            from ati_shared_sdk.common.market_data.daily_clock_transport import manifest_owner
            manifest_owner(manifest,symbol=unique[0][0],timeframe=unique[0][1],
                           start=request.start_time,end=request.end_time,owner_ref=daily_clock_owner_ref)
        if source_coverage is not None:
            _validate_source_coverage_identity(source_coverage, manifest)
            from ati_shared_sdk.common.market_data.coverage_contract import validate_prepared_context_history
            validate_prepared_context_history(source_coverage, manifest, requirements=context_requirements,
                                               evaluation_start=context_evaluation)
            # Per-request proof metadata is not part of the shared raw preparation.
            # Copy rather than mutating a manifest owned by another single-flight waiter.
            manifest = dict(manifest)
            execution = request.execution
            if getattr(execution, "researchDatasetRoles", None) is not None:
                manifest.update(
                    datasetRoles=dict(execution.researchDatasetRoles),
                    contextHistoryRequirements=dict(execution.researchContextHistoryRequirements),
                    contextEvaluationStartTime=execution.researchContextEvaluationStartTime,
                )
                if context_source_windows is not None:
                    manifest["contextSourceWindows"] = {key: dict(value) for key, value in context_source_windows.items()}
                    manifest["contextReadWindows"] = {key: dict(value) for key, value in context_read_windows.items()}
        if native_requested:
            native_coverage = await resolve_native_bar_coverage(
                request, self._cache_reader, datasets=unique, manifest=manifest,
                allow_observed=not no_overnight)
            _validate_source_coverage_identity(native_coverage, manifest)
            exact = [row for row in native_coverage if row.get("coverageBasis") != "OBSERVED_TIMESTAMPS"]
            observed = [row for row in native_coverage if row.get("coverageBasis") == "OBSERVED_TIMESTAMPS"]
            manifest = dict(manifest)
            if exact:
                manifest["nativeActualBarCoverage"] = exact
            if observed:
                manifest["nativeObservedBarCoverage"] = observed
        if no_overnight:
            from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile

            windows, evidence = [], []
            frozen = getattr(request.execution, "noOvernightSessionProfile", None)
            frozen_rows = getattr(request.execution, "noOvernightSessionWindows", None)
            frozen_coverage, original_catalog = {}, {}
            allow_missing_bars = _request_allows_missing_bars(request)
            if frozen is not None:
                if not isinstance(frozen, Mapping) or frozen.get("session") != no_overnight_session:
                    raise ValueError("no_overnight_frozen_session_mismatch")
                allow_missing_bars = _validate_calendar_coverage_option(request, frozen)
                bounds = frozen.get("window") or {}
                lower = _research_window_timestamp(bounds.get("startTime"))
                upper = _research_window_timestamp(bounds.get("endTime"))
                if not lower <= request.start_time < request.end_time <= upper:
                    raise ValueError("no_overnight_frozen_window_mismatch")
                frozen_coverage = {row["datasetKey"]: row for row in frozen.get("coverage", []) if isinstance(row, Mapping)}
            timezones: dict[str, str] = {}
            for symbol in dict.fromkeys(str(item).strip().upper() for item in request.symbols):
                dataset = _dataset_key(symbol, request.timeframe)
                dataset_key = "|".join(dataset)
                source_profile = (manifest.get("datasetProfiles") or {}).get(dataset_key)
                if not isinstance(source_profile, Mapping):
                    raise ValueError(f"no_overnight_calendar_source_profile_missing: {dataset_key}")
                profile = exact_session_profile(str(source_profile.get("calendar") or ""),
                    no_overnight_session, str(source_profile.get("instrumentId") or ""), dataset[1])
                # Ordinary historical replay includes its final bar label;
                # the exact-coverage API is end-exclusive. Include that label
                # in its proof rather than overlooking a missing final minute.
                exclusive = bool((manifest.get("datasetEndExclusive") or {}).get(dataset_key))
                exclusive = exclusive or getattr(request.execution, "researchSessionWindows", None) is not None
                coverage_end = request.end_time if exclusive or dataset in tail_plan else request.end_time + timedelta(microseconds=1)
                rows, provenance = await prepare_no_overnight_calendar(self._query_client, [dataset],
                    start=request.start_time, end=coverage_end, session=no_overnight_session,
                    timezone_name=profile.timezone, liquidation_offsets=_request_liquidation_offsets(request),
                    source_bindings=source_bindings,
                    registered_tail=tail_plan.get(dataset),
                    allow_missing_bars=allow_missing_bars)
                for row in provenance["coverage"]:
                    if frozen is not None:
                        original = frozen_coverage.get(dataset_key)
                        identity_changed = not isinstance(original, Mapping) or any(original.get(field) != row.get(field)
                                for field in ("datasetVersion", "manifestHash", *_CALENDAR_SOURCE_IDENTITY_FIELDS))
                        if identity_changed:
                            record_source_observation(request, manifest,
                                warning='FROZEN_CALENDAR_SOURCE_METADATA_CHANGED')
                        if isinstance(original, Mapping) and any(
                            original.get(field) != row.get(field) for field, _ in CALENDAR_CATALOG_FIELDS
                        ):
                            # Preserve the original command identity separately.
                            # The replay profile below always records actual data.
                            recorded = {field: original.get(field) for field, _ in CALENDAR_CATALOG_FIELDS}
                            original_end = _research_window_timestamp(original["window"]["endTime"])
                            prepared_end = _research_window_timestamp(row["window"]["endTime"])
                            if original_end == request.end_time and prepared_end == original_end + timedelta(microseconds=1):
                                recorded["coverageEndTime"] = original["window"]["endTime"]
                            original_catalog[dataset_key] = recorded
                        original_windows = {item.get("date"): item for item in (frozen_rows or [])
                                            if isinstance(item, Mapping) and item.get("symbol") == symbol}
                        for current in rows:
                            previous = original_windows.get(current["date"], {})
                            if not previous or calendar_session_window(previous) != calendar_session_window(current):
                                raise ValueError(f"no_overnight_frozen_calendar_mismatch: {dataset_key}")
                windows.extend(rows)
                evidence.extend(provenance["coverage"])
                timezones[symbol] = profile.timezone
            request.execution.noOvernightSessionWindows = windows
            request.execution.noOvernightSessionProfile = {
                "schemaVersion": "no-overnight-session-calendar.v1", "session": no_overnight_session,
                "timezones": timezones, "source": "studio-market-data.exact-session-coverage",
                "window": {"startTime": request.start_time.isoformat(), "endTime": request.end_time.isoformat()},
                "coverage": evidence,
                **({"requireCompleteCoverage": False} if allow_missing_bars else {}),
            }
            _set_study_simulation_sessions(request)
            # Proof belongs to this request, not the shared preparation task.
            manifest = dict(manifest)
            if original_catalog:
                manifest[FROZEN_CALENDAR_CATALOG_IDENTITIES] = original_catalog
            manifest["noOvernightSessionCalendarHash"] = _no_overnight_calendar_hash(request.execution)
        from ati_shared_sdk.common.market_data.observed_bar_sessions import bind_prepared as bind_observed_days
        manifest = await bind_observed_days(request, manifest, self._cache_reader,
            params=_request_no_overnight_params(request),
            read_options=_historical_read_options(historical_model, resolved_evidence))
        from ati_shared_sdk.common.market_data.input_sessions import bind_prepared_input_sessions
        manifest = bind_prepared_input_sessions(request, manifest)
        if tail_plan:
            manifest = {**manifest, "registeredEmptyTailProofs": {
                "|".join(dataset): proof.evidence() for dataset, proof in tail_plan.items()}}
        if source_coverage is not None:
            # Original command evidence is separate from actual prepared data.
            # Only the owner may validate/use it to match an existing child;
            # it never supplies data identity or authority for this execution.
            manifest = {**manifest, "frozenResearchSourceCoverage": deepcopy(original_source_coverage)}
        record_source_observation(request, manifest)
        locator = encode_reference_locator(manifest)
        request.market_data_snapshot_locator = locator
        return locator

    async def _prepare_with_history(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start_times: Mapping[tuple[str, str], datetime],
        default_start: datetime,
        end: datetime,
        require_complete_coverage: bool,
        required_coverage_start: datetime,
        required_coverage_end: datetime,
        history_requirements: Mapping[tuple[str, str], HistoryRequirement],
        end_times: Mapping[tuple[str, str], datetime] | None = None,
        dataset_end_exclusive: Mapping[tuple[str, str], bool] | None = None,
        adjustment_view: str | None = None,
        research_data_window: tuple[datetime, datetime] | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        pinned_read: bool = False,
        source_identity_only_pin: bool = False,
        context_rows: list[Mapping[str, Any]] | None = None,
        context_requirements: Mapping[str, int] | None = None,
        context_evaluation: str | None = None,
        context_read_windows: Mapping[str, Mapping[str, str]] | None = None,
        include_regime_source: bool = False,
        record_selection_time: bool = False,
        microstructure_adapter: Mapping[str, Any] | None = None,
        daily_clock_owner_ref: str | None = None,
        allow_leading_warmup: bool = False,
        prior_cash_poc_source: tuple[str, str] | None = None,
        registered_start_limits: Mapping[tuple[str, str], datetime] | None = None,
        input_session_contract: Mapping[str, Any] | None = None,
        historical_bar_model: Mapping[str, Any] | None = None,
        resolved_evidence: Any = None,
        historical_evidence_authority: Any = None,
        warmup_request: Any = None,
        warmup_main_sources: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Expand deficient history before freezing a worker's references.

        Manifest row counts include the evaluation window and cannot establish
        causal warmup. Read the shared references and validate their actual
        prefix at the first evaluation row instead. Ordinary replay can advance
        its execution boundary when prehistory is exhausted; frozen research
        retains exact admission. No worker acquires HTTP data or expands history.
        """
        starts = {dataset: start_times.get(dataset, default_start) for dataset in datasets}
        ends = {dataset: (end_times or {}).get(dataset, end) for dataset in datasets}
        if research_data_window is not None:
            for dataset in datasets:
                starts[dataset], ends[dataset] = _bounded_research_read(
                    research_data_window, starts[dataset], ends[dataset],
                )
        from ati_shared_sdk.common.market_data.input_sessions import input_session_source_bounds
        input_bounds = input_session_source_bounds(input_session_contract)
        from ati_shared_sdk.common.market_data.warmup_prefix import prepare_prefixes, read_prefix, FIELD as WARMUP_FIELD
        prefixes = (await prepare_prefixes(self._query_client, self._cache_reader, warmup_request,
            datasets, history_requirements, dict(warmup_main_sources or {})) if warmup_request is not None else {})
        reports: dict[str, Any] = {}
        attempts = 0
        for attempt in range(_WORKFLOW_HISTORY_PREPARE_MAX_ATTEMPTS):
            attempts = attempt + 1
            preparation_step("preparing_references", attempt=attempts, totalRows=None)
            manifest = await self._prepare_references(
                datasets,
                start_times=starts,
                default_start=default_start,
                end=end,
                end_times=ends,
                require_complete_coverage=require_complete_coverage,
                required_coverage_start=required_coverage_start,
                required_coverage_end=required_coverage_end,
                adjustment_view=adjustment_view,
                research_data_window=research_data_window,
                **({"include_regime_source": True} if include_regime_source else {}),
                **({"record_selection_time": True} if record_selection_time else {}),
                **({"microstructure_adapter":microstructure_adapter} if microstructure_adapter is not None else {}),
                **({"daily_clock_owner_ref":daily_clock_owner_ref} if daily_clock_owner_ref is not None else {}),
                **_historical_read_options(historical_bar_model, resolved_evidence),
                **({"historical_evidence_authority": historical_evidence_authority} if historical_evidence_authority is not None else {}),
                **({"source_bindings":source_bindings} if source_bindings else {}),
                **({"pin_source_identity": True} if pinned_read or source_identity_only_pin or context_rows or source_bindings or input_session_contract else {}),
                **({"dataset_end_exclusive": {
                    **dict(dataset_end_exclusive or {}),
                    **({dataset: True for dataset in datasets} if pinned_read or input_session_contract else {}),
                    **({tuple(key.split("|")): True for key in context_read_windows}
                       if context_read_windows is not None else {}),
                }} if dataset_end_exclusive or pinned_read or input_session_contract or context_read_windows is not None else {}),
            )
            preparation_step("validating_history", attempt=attempts,
                             totalRows=prepared_manifest_total_rows(manifest))
            # Freeze bounds even for a single dataset; worker recovery must not
            # recompute the original, narrower wall-clock estimate.
            manifest = dict(manifest)
            manifest["datasetStartTimes"] = {
                f"{symbol}|{timeframe}": value.isoformat()
                for (symbol, timeframe), value in starts.items()
            }
            manifest["datasetEndTimes"] = {
                f"{symbol}|{timeframe}": ends[(symbol, timeframe)].isoformat()
                for symbol, timeframe in datasets
            }
            if context_read_windows is not None:
                manifest["contextReadWindows"] = {key: dict(value) for key, value in context_read_windows.items()}
            if research_data_window is not None:
                _validate_research_data_manifest(manifest, research_data_window)
            from ati_shared_sdk.common.market_data.input_sessions import bind_prepared_input_contract, filter_prepared_source_bars
            manifest = bind_prepared_input_contract(input_session_contract, manifest)
            if not history_requirements and not context_rows and prior_cash_poc_source is None:
                if allow_leading_warmup:
                    return await self._freeze_ready_primary_start(manifest, datasets[0],
                        start=required_coverage_start, end=min(ends[datasets[0]], required_coverage_end),
                        attempts=attempts, coverage={}, historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence)
                return manifest
            locator = encode_reference_locator(manifest)
            insufficient: dict[tuple[str, str], tuple[int, int]] = {}
            exhausted_sources: dict[str, str] = {}
            reports = {}
            for dataset, requirement in history_requirements.items():
                symbol, timeframe = dataset
                bars = await self._cache_reader.read_bars(
                    locator, symbol=symbol, timeframe=timeframe,
                    start=starts[dataset], end=ends[dataset],
                    first_at_or_after=required_coverage_start,
                    **_historical_read_options(historical_bar_model, resolved_evidence),
                    **({"required_read_semantics_version": BAR_READ_SEMANTICS_VERSION} if context_rows else {}),
                )
                bars = filter_prepared_source_bars(input_session_contract, manifest, bars,
                    symbol=symbol, timeframe=timeframe)
                prefix_key = f"{symbol}|{timeframe}"
                if prefix_key in prefixes:
                    if not bars or _history_bar_timestamp(bars[0]) < required_coverage_start:
                        raise ValueError("market_data_warmup_prefix_invalid: main source already has context or no evaluation row")
                    prefix = dict(prefixes[prefix_key])
                    prefix["firstEvaluationTime"] = _history_bar_timestamp(bars[0]).isoformat()
                    from ati_shared_sdk.common.market_data.warmup_prefix import validate_plan
                    validate_plan(prefix_key, prefix, manifest)
                    manifest.setdefault(WARMUP_FIELD, {})[prefix_key] = prefix
                    bars = [*await read_prefix(self._cache_reader, prefix_key, prefix), *bars]
                preparation_step("validating_history", history_rows=len(bars))
                report = first_evaluation_history_coverage(bars, requirement, required_coverage_start)
                reports[f"{symbol}|{timeframe}"] = {
                    **report.as_dict(),
                    "evaluationTimestamp": (
                        _history_bar_timestamp(bars[report.evaluation_index]).isoformat()
                        if bars else None
                    ),
                }
                if not report.ready:
                    # Use the worst observed shortfall, including comparable
                    # session-time samples when the compiler requires them.
                    gap = max(
                        report.gaps,
                        key=lambda item: item.required / max(item.available, 1),
                    )
                    insufficient[dataset] = (gap.required, gap.available)
                    # The query owner observes this bound on the same source as
                    # the references. A shortfall after reading from that bound
                    # cannot be repaired by requesting earlier calendar dates.
                    source_starts = manifest.get("sourceCoverageStartTimes")
                    source_start = (source_starts.get(f"{symbol}|{timeframe}")
                                    if isinstance(source_starts, Mapping) else None)
                    registered_start = (registered_start_limits or {}).get(dataset)
                    if registered_start is not None:
                        source_start = (max(registered_start, _history_bar_timestamp({"timestamp": source_start}))
                                        if source_start is not None else registered_start)
                    if source_start is not None:
                        floor = _history_bar_timestamp({"timestamp": source_start})
                        reports[f"{symbol}|{timeframe}"]["sourceCoverageStartTime"] = floor.isoformat()
                        if starts[dataset] <= floor:
                            exhausted_sources[f"{symbol}|{timeframe}"] = floor.isoformat()
            if context_rows:
                from ati_shared_sdk.common.market_data.coverage_contract import prepared_context_prefix_counts
                context_counts = prepared_context_prefix_counts(context_rows, manifest,
                                                               evaluation_start=context_evaluation)
                for key, available in context_counts.items():
                    required = context_requirements[key]
                    reports.setdefault(key, {})["closedAvailableContext"] = {
                        "required": required, "available": available, "evaluationTimestamp": context_evaluation,
                    }
                    if available < required:
                        dataset = tuple(key.split("|"))
                        old = insufficient.get(dataset)
                        if old is None or required / max(available, 1) > old[0] / max(old[1], 1):
                            insufficient[dataset] = (required, available)
            if not insufficient:
                if prior_cash_poc_source is not None:
                    from .prior_session_poc import prior_session_poc_boundary

                    minute_key = "|".join(prior_cash_poc_source)
                    source_start = (manifest.get("sourceCoverageStartTimes") or {}).get(minute_key)
                    poc_starts = dict(starts)
                    if source_start is not None:
                        poc_starts[prior_cash_poc_source] = max(starts[prior_cash_poc_source],
                            _history_bar_timestamp({"timestamp": source_start}))
                    ready = await prior_session_poc_boundary(
                        self._cache_reader, locator, primary=datasets[0], minute=prior_cash_poc_source,
                        starts=poc_starts, ends=ends, start=required_coverage_start, end=required_coverage_end,
                        primary_requirement=history_requirements.get(datasets[0], HistoryRequirement()),
                    )
                    if ready is None:
                        raise HistoricalWarmupNeverReady("prior_cash_poc_warmup_unavailable")
                    boundary, prior_close = ready
                    skipped = boundary > required_coverage_start
                    manifest["historyPreparation"] = {
                        "version": HISTORY_EXECUTION_VERSION,
                        "requestedStartTime": required_coverage_start.isoformat(),
                        "evaluationStartTime": boundary.isoformat(),
                        "executionStartTime": boundary.isoformat(),
                        "warmupSkippedInterval": {"startTime": required_coverage_start.isoformat(),
                            "endTime": boundary.isoformat(), "endExclusive": True} if skipped else None,
                        **({"warmupReason": "waiting_for_complete_prior_cash_session"}
                           if skipped and prior_close > required_coverage_start else {}),
                        "priorCashSessionClose": prior_close.isoformat(),
                        "attempts": attempts, "coverage": reports,
                    }
                    return manifest
                if allow_leading_warmup:
                    return await self._freeze_ready_primary_start(manifest, datasets[0],
                        start=required_coverage_start, end=min(ends[datasets[0]], required_coverage_end),
                        attempts=attempts, coverage=reports, historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence)
                manifest["historyPreparation"] = {
                    "version": SIMULATION_HISTORY_PREPARATION_VERSION,
                    "evaluationStartTime": required_coverage_start.isoformat(),
                    "requestedStartTime": required_coverage_start.isoformat(),
                    "attempts": attempt + 1,
                    "coverage": reports,
                }
                return manifest
            expandable = {dataset: gap for dataset, gap in insufficient.items()
                          if "|".join(dataset) not in exhausted_sources}
            if not expandable:
                break
            if attempt + 1 < _WORKFLOW_HISTORY_PREPARE_MAX_ATTEMPTS:
                previous_starts = dict(starts)
                _expand_history_starts(starts, required_coverage_start, expandable, max_growth=4)
                if research_data_window is not None:
                    for dataset in insufficient:
                        starts[dataset] = max(starts[dataset], research_data_window[0])
                for dataset, (lower, _) in input_bounds.items():
                    starts[dataset] = max(starts[dataset], lower)
                for dataset, lower in (registered_start_limits or {}).items():
                    starts[dataset] = max(starts[dataset], lower)
                for row in context_rows or []:
                    dataset = tuple(row["datasetKey"].split("|"))
                    floor = _history_bar_timestamp({"timestamp": row["contextProof"]["readWindow"]["startTime"]})
                    starts[dataset] = max(starts[dataset], floor)
                    if context_read_windows is not None:
                        starts[dataset] = _history_bar_timestamp({"timestamp": context_read_windows[row["datasetKey"]]["startTime"]})
                if starts == previous_starts:
                    break
        if allow_leading_warmup:
            return await self._prepare_execution_boundary(
                manifest, datasets, starts=starts, ends=ends,
                requirements=history_requirements, start=required_coverage_start,
                end=required_coverage_end, attempts=attempts,
                historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence,
            )
        bounds = {
            f"{symbol}|{timeframe}": value.isoformat()
            for (symbol, timeframe), value in starts.items()
        }
        window_detail = f"researchDataWindow={research_data_window}; " if research_data_window is not None else ""
        raise HistoricalWarmupInsufficient(
            "history_coverage_insufficient: historical data is not ready at the first evaluation row "
            f"after {attempts} preparation attempts; "
            f"{window_detail}"
            f"datasetStartTimes={bounds}; "
            f"sourceCoverageExhausted={exhausted_sources}; "
            f"coverage={reports}. "
            f"{HistoricalWarmupInsufficient.status_message}"
        )

    async def _freeze_ready_primary_start(self, manifest, primary, *, start, end, attempts, coverage,
                                          historical_bar_model=None, resolved_evidence=None):
        preparation_step("finding_execution_boundary")
        rows = await self._cache_reader.read_bars(encode_reference_locator(manifest),
            symbol=primary[0], timeframe=primary[1], start=start, end=end, first_at_or_after=start,
            **_historical_read_options(historical_bar_model, resolved_evidence))
        preparation_step("validating_execution_boundary", history_rows=len(rows))
        if not rows:
            raise HistoricalWarmupInsufficient("history_coverage_insufficient: no executable primary row")
        boundary = _history_bar_timestamp(rows[0])
        result = dict(manifest)
        result["historyPreparation"] = {
            "version": HISTORY_EXECUTION_VERSION, "requestedStartTime": start.isoformat(),
            "evaluationStartTime": boundary.isoformat(), "executionStartTime": boundary.isoformat(),
            "warmupSkippedInterval": ({"startTime": start.isoformat(), "endTime": boundary.isoformat(),
                "endExclusive": True} if boundary > start else None),
            "attempts": attempts, "coverage": coverage,
        }
        return result

    async def _first_ready_timestamp(
        self, manifest, dataset, *, start, end, evaluation_start, requirement,
        use_prior_context=False, historical_bar_model=None, resolved_evidence=None,
    ):
        """Retain only the unready clock prefix; exhaust the owner iterator.

        Continuing after readiness is essential: a corrupt/expired later payload
        must fail preparation rather than turn into an apparently successful skip.
        OHLC decoding and caches remain owned by the existing Redis reader.
        """
        locator = encode_reference_locator(manifest)
        key = "|".join(dataset)
        if start > end:
            return None
        rows = []
        result = None
        def find_boundary(*, complete=False):
            # A context source need not publish a new bar at every primary label.
            # Its latest existing causal row may already satisfy the requirement.
            # Only certify that predecessor after passing the target clock or EOF.
            if use_prior_context and rows:
                stamps = [_history_bar_timestamp(row) for row in rows]
                if complete or stamps[-1] >= evaluation_start:
                    index = bisect_right(stamps, evaluation_start) - 1
                    if index >= 0 and HistoryCoveragePlanner().evaluate(
                        tuple(rows[:index + 1]), requirement, evaluation_index=index,
                    ).ready:
                        return evaluation_start
            index = first_ready_history_index(rows, requirement, evaluation_start)
            return _history_bar_timestamp(rows[index]) if index is not None else None
        iterator = self._cache_reader.iter_timestamp_batches(
            locator, symbol=dataset[0], timeframe=dataset[1], start=start, end=end,
            source_version=(manifest.get("sourceDatasetVersions") or {}).get(key),
            source_manifest=(manifest.get("sourceManifestHashes") or {}).get(key),
            **_historical_read_options(historical_bar_model, resolved_evidence),
        ) if start < end else None
        if iterator is not None:
            try:
                async for batch in iterator:
                    preparation_step("finding_execution_boundary", history_rows=len(batch))
                    if result is not None:
                        continue
                    rows.extend({"timestamp": stamp} for stamp in batch)
                    result = find_boundary()
                    if result is not None:
                        rows.clear()
            finally:
                await iterator.aclose()
        # Clock iteration is exclusive; ordinary replay also includes end labels.
        final = await self._cache_reader.read_bars(locator, symbol=dataset[0],
            timeframe=dataset[1], start=end, end=end,
            **_historical_read_options(historical_bar_model, resolved_evidence))
        if result is None:
            rows.extend(final)
            result = find_boundary(complete=True)
        return result

    async def _prepare_execution_boundary(
        self, manifest, datasets, *, starts, ends, requirements, start, end, attempts,
        historical_bar_model=None, resolved_evidence=None,
    ):
        # Seek a common ready boundary, then align it to an actual primary label.
        # Each advance is proven against the same frozen source prefixes. Different
        # same-clock buckets can lose readiness, so taking max(firstReady) alone
        # would be incorrect for multi-source strategies.
        boundary = start
        while boundary <= end:
            previous = boundary
            for dataset, requirement in requirements.items():
                ready = await self._first_ready_timestamp(manifest, dataset,
                    start=starts[dataset], end=min(ends[dataset], end),
                    evaluation_start=boundary, requirement=requirement,
                    use_prior_context=dataset != datasets[0], historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence)
                if ready is None:
                    raise HistoricalWarmupNeverReady(
                        f"history_coverage_insufficient: warmup_never_ready: {'|'.join(dataset)} never becomes ready "
                        f"within requested window {start.isoformat()} — {end.isoformat()}.")
                boundary = max(boundary, ready)
            primary = datasets[0]
            single_primary = len(requirements) == 1 and primary in requirements
            ready = boundary if single_primary else await self._first_ready_timestamp(manifest, primary,
                start=max(starts[primary], boundary), end=min(ends[primary], end),
                evaluation_start=boundary, requirement=HistoryRequirement(), historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence)
            if ready is None:
                raise HistoricalWarmupNeverReady("history_coverage_insufficient: warmup_never_ready: no executable primary row after warmup")
            boundary = max(boundary, ready)
            if boundary == previous or single_primary:
                result = dict(manifest)
                result["historyPreparation"] = {
                    "version": HISTORY_EXECUTION_VERSION,
                    "requestedStartTime": start.isoformat(),
                    "evaluationStartTime": boundary.isoformat(),
                    "executionStartTime": boundary.isoformat(),
                    "warmupSkippedInterval": {"startTime": start.isoformat(),
                        "endTime": boundary.isoformat(), "endExclusive": True},
                    "attempts": attempts,
                }
                return result
        raise HistoricalWarmupNeverReady("history_coverage_insufficient: warmup_never_ready: warmup consumes the requested window")

    async def _prepare_references(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start_times: Mapping[tuple[str, str], datetime],
        default_start: datetime,
        end: datetime,
        require_complete_coverage: bool,
        required_coverage_start: datetime | None = None,
        required_coverage_end: datetime | None = None,
        adjustment_view: str | None = None,
        end_times: Mapping[tuple[str, str], datetime] | None = None,
        research_data_window: tuple[datetime, datetime] | None = None,
        pin_source_identity: bool = False,
        dataset_end_exclusive: Mapping[tuple[str, str], bool] | None = None,
        source_bindings: Mapping[str, Mapping[str, str]] | None = None,
        include_regime_source: bool = False,
        record_selection_time: bool = False,
        microstructure_adapter: Mapping[str, Any] | None = None,
        daily_clock_owner_ref: str | None = None,
        historical_bar_model: Mapping[str, Any] | None = None,
        resolved_evidence: Any = None,
        historical_evidence_authority: Any = None,
    ) -> dict[str, Any]:
        if daily_clock_owner_ref is not None and (len(datasets) != 1 or datasets[0][1] != "1d"):
            raise ValueError("daily_clock_single_dataset_required")
        if is_historical_bar_model(historical_bar_model):
            pin_source_identity = True
        effective_starts = {
            dataset: start_times.get(dataset, default_start)
            for dataset in datasets
        }
        effective_ends = {dataset: (end_times or {}).get(dataset, end) for dataset in datasets}
        pairs = set(datasets)
        trade_bar_pairs = {symbol for symbol, frame in pairs if frame == "5m" and (symbol, "1m") in pairs}
        # A combined bound query forces exclusive ends for every dataset.
        # Keep that same contract when differing history bounds require split
        # preparation, so grouping cannot change replay endpoint semantics.
        end_flags = {dataset: is_historical_bar_model(historical_bar_model) or bool(source_bindings) or (dataset_end_exclusive or {}).get(dataset, False)
                     for dataset in datasets}
        if (len(set(effective_starts.values())) <= 1 and len(set(effective_ends.values())) <= 1
                and len(set(end_flags.values())) <= 1):
            read_end = next(iter(effective_ends.values()), end)
            manifest = await self._query_client.prepare_references(
                datasets,
                start=next(iter(effective_starts.values()), default_start),
                end=read_end,
                adjustment_view=adjustment_view or "qfq_split",
                require_complete_coverage=require_complete_coverage,
                required_coverage_start=required_coverage_start,
                required_coverage_end=min(required_coverage_end, read_end) if required_coverage_end else None,
                **({"include_trade_bar_source": True} if trade_bar_pairs else {}),
                **({"source_bindings":source_bindings} if source_bindings else {}),
                **({"pin_source_identity": True} if pin_source_identity else {}),
                **_historical_read_options(historical_bar_model, resolved_evidence),
                **({"historical_evidence_authority": historical_evidence_authority} if historical_evidence_authority is not None else {}),
                **({"end_exclusive": True} if any(end_flags.values()) else {}),
                **({"include_regime_source": True} if include_regime_source else {}),
                **({"record_selection_time": True} if record_selection_time else {}),
                **({"microstructure_adapter":microstructure_adapter} if microstructure_adapter is not None else {}),
                **({"daily_clock_owner_ref":daily_clock_owner_ref} if daily_clock_owner_ref is not None else {}),
            )
            _validate_manifest_adjustment_view(manifest, adjustment_view)
            _validate_historical_manifest(manifest, historical_bar_model, resolved_evidence)
            if research_data_window is not None:
                _validate_research_data_manifest(manifest, research_data_window, require_frozen_bounds=False)
            return manifest
        # The market-data service reads Parquet through native pyarrow.  Two
        # concurrent sessions against the same asset can enter the reader at
        # once and crash the service process.  Per-dataset starts are uncommon
        # and preparation happens before dispatch, so serialize these small
        # requests for deterministic snapshot creation.
        manifests = []
        for dataset in datasets:
            manifests.append(
                await self._query_client.prepare_references(
                    [dataset],
                    start=effective_starts[dataset],
                    end=effective_ends[dataset],
                    adjustment_view=adjustment_view or "qfq_split",
                    require_complete_coverage=require_complete_coverage,
                    required_coverage_start=required_coverage_start,
                    required_coverage_end=(min(required_coverage_end, effective_ends[dataset])
                                           if required_coverage_end else None),
                    **({"include_trade_bar_source": True} if dataset[0] in trade_bar_pairs and dataset[1] in {"1m", "5m"} else {}),
                    **({"source_bindings":{"|".join(dataset):source_bindings["|".join(dataset)]}}
                       if source_bindings and "|".join(dataset) in source_bindings else {}),
                    **({"pin_source_identity": True} if pin_source_identity else {}),
                    **_historical_read_options(historical_bar_model, resolved_evidence),
                    **({"historical_evidence_authority": historical_evidence_authority} if historical_evidence_authority is not None else {}),
                    **({"end_exclusive": True} if end_flags[dataset] else {}),
                    **({"include_regime_source": True} if include_regime_source else {}),
                    **({"record_selection_time": True} if record_selection_time else {}),
                **({"microstructure_adapter":microstructure_adapter} if microstructure_adapter is not None else {}),
                **({"daily_clock_owner_ref":daily_clock_owner_ref} if daily_clock_owner_ref is not None else {}),
                )
            )
            _validate_manifest_adjustment_view(manifests[-1], adjustment_view)
            _validate_historical_manifest(manifests[-1], historical_bar_model, resolved_evidence)
            if research_data_window is not None:
                _validate_research_data_manifest(manifests[-1], research_data_window, require_frozen_bounds=False)
        identities: dict[str, dict[str, Any]] = {
            "datasetVersions": {}, "manifestHashes": {},
            "sourceDatasetVersions": {}, "sourceManifestHashes": {},
            "adjustmentIdentities": {}, "datasetRowCounts": {}, "datasetProfiles": {},
            "sourceCoverageStartTimes": {},
            **({"historicalBarAttestations": {}} if is_historical_bar_model(historical_bar_model) else {}),
            **({"referenceSelectionStartedAtByDataset": {}, "referencePreparedAtByDataset": {}}
               if any(manifest.get("referenceSelectionStartedAtByDataset") for manifest in manifests) else {}),
        }
        for manifest in manifests:
            for field, combined in identities.items():
                values = manifest.get(field)
                if not isinstance(values, Mapping):
                    continue
                for dataset_key, value in values.items():
                    if dataset_key in combined and combined[dataset_key] != value:
                        raise ValueError(
                            f"market_data_identity_conflict:{field}:{dataset_key}"
                        )
                    combined[dataset_key] = value
        read_versions = [manifest.get("readSemanticsVersion") for manifest in manifests]
        read_version = (
            read_versions[0] if read_versions and isinstance(read_versions[0], str)
            and all(version == read_versions[0] for version in read_versions) else None
        )
        return {
            "datasets": list(datasets),
            **({"historicalBarModel": normalize_historical_bar_model(historical_bar_model)}
               if is_historical_bar_model(historical_bar_model) else {}),
            "readSemanticsVersion": read_version,
            "referencePreparationComplete": all(manifest.get("referencePreparationComplete") is True for manifest in manifests),
            **({"sourceIdentityPinned": all(manifest.get("sourceIdentityPinned") is True for manifest in manifests)}
               if pin_source_identity else {}),
            "endExclusive": all(manifest.get("endExclusive") is True for manifest in manifests),
            "datasetEndExclusive": {
                f"{symbol}|{timeframe}": manifest.get("endExclusive", False)
                for (symbol, timeframe), manifest in zip(datasets, manifests, strict=True)
            },
            "startTime": min(effective_starts.values()).isoformat(),
            "endTime": max(effective_ends.values()).isoformat(),
            "adjustmentView": adjustment_view or "qfq_split",
            **identities,
            "adjustmentEvidence": {
                str(dataset_key): dict(evidence)
                for manifest in manifests
                for dataset_key, evidence in (manifest.get("adjustmentEvidence") or {}).items()
            },
            "datasetStartTimes": {
                f"{symbol}|{timeframe}": effective_starts[(symbol, timeframe)].isoformat()
                for symbol, timeframe in datasets
            },
            "datasetEndTimes": {
                f"{symbol}|{timeframe}": effective_ends[(symbol, timeframe)].isoformat()
                for symbol, timeframe in datasets
            },
            "references": [
                reference
                for manifest in manifests
                for reference in manifest.get("references", [])
            ],
        }

    async def fetch_bars(
        self,
        request: Any,
        symbol: str,
        timeframe: str,
        *,
        start: datetime,
        end: datetime,
        required_read_semantics_version: str | None = None,
        include_regime_metadata: bool | None = None,
    ) -> list[dict[str, Any]]:
        historical_model = request_historical_bar_model(request)
        resolved_evidence = request_historical_source_evidence(request)
        historical_evidence_authority = request_historical_evidence_authority(request)
        source_bindings = validate_request_source_bindings(request)
        validate_request_market_data_adjustment(request)
        window = validate_request_research_data_window(request)
        roles = getattr(getattr(request, "execution", None), "researchDatasetRoles", None)
        if isinstance(roles, Mapping) and "HIGHER_CONTEXT" in roles.values():
            if required_read_semantics_version not in (None, BAR_READ_SEMANTICS_VERSION):
                raise ValueError("native context replay requires current bar read semantics")
            required_read_semantics_version = BAR_READ_SEMANTICS_VERSION
        if window is not None:
            start, end = _bounded_research_read(window, start, end)
        if include_regime_metadata is None:
            include_regime_metadata = _workflow_uses_regime_metadata(getattr(request, "workflow_snapshot", None))
        workflow = getattr(request, "workflow_snapshot", None)
        confirm_historical_closure = (
            bool(getattr(request, "symbols", ()))
            and _dataset_key(symbol, timeframe) == _dataset_key(request.symbols[0], request.timeframe)
            and _workflow_uses_position_context(workflow)
        )
        if confirm_historical_closure and required_read_semantics_version is None:
            required_read_semantics_version = BAR_READ_SEMANTICS_VERSION
        from ati_shared_sdk.common.market_data.registered_read_tail import ordinary_bound_read, instant
        if source_bindings and ordinary_bound_read(request):
            # Replay consumes the same frozen acquisition range; it cannot ask
            # for the optional hint prefix or proved empty civil tail again.
            manifest = decode_reference_locator(request.market_data_snapshot_locator)
            key = "|".join(_dataset_key(symbol, timeframe))
            lower = (manifest.get("datasetStartTimes") or {}).get(key)
            upper = (manifest.get("datasetEndTimes") or {}).get(key)
            if lower is not None:
                start = max(start, instant(lower))
            if upper is not None:
                end = min(end, instant(upper))
        bars = await self._cache_reader.read_bars(
            request.market_data_snapshot_locator,
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            **({"required_read_semantics_version": required_read_semantics_version}
               if required_read_semantics_version is not None else {}),
            **({"include_regime_metadata": True} if include_regime_metadata else {}),
            **({"confirm_historical_closure": True} if confirm_historical_closure else {}),
            **_historical_read_options(historical_model, resolved_evidence),
        )
        if not getattr(request, "market_data_warmup_source_bindings", None):
            return bars
        from ati_shared_sdk.common.market_data.warmup_prefix import prepend_first_page
        return await prepend_first_page(self._cache_reader,
            decode_reference_locator(request.market_data_snapshot_locator),
            "|".join(_dataset_key(symbol, timeframe)), bars)

    async def prepare_workflow_references(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start_times: Mapping[tuple[str, str], datetime],
        end: datetime,
        required_rows: Mapping[tuple[str, str], int] | None = None,
        include_regime_source: bool = False,
    ) -> str:
        """Materialize immutable Redis references before a workflow reaches a worker."""
        normalized_datasets = [
            (
                str(symbol).strip().upper(),
                str(timeframe).removeprefix("bar_").strip().lower(),
            )
            for symbol, timeframe in datasets
        ]
        effective_starts = {
            (
                str(symbol).strip().upper(),
                str(timeframe).removeprefix("bar_").strip().lower(),
            ): value
            for (symbol, timeframe), value in start_times.items()
        }
        normalized_requirements = {
            (
                str(symbol).strip().upper(),
                str(timeframe).removeprefix("bar_").strip().lower(),
            ): max(int(count), 1)
            for (symbol, timeframe), count in (required_rows or {}).items()
        }

        manifest: dict[str, Any] = {}
        row_counts: dict[tuple[str, str], int] = {}
        for attempt in range(_WORKFLOW_HISTORY_PREPARE_MAX_ATTEMPTS):
            manifest = await self._prepare_references(
                normalized_datasets,
                start_times=effective_starts,
                default_start=min(effective_starts.values()),
                end=end,
                require_complete_coverage=False,
                required_coverage_start=None,
                required_coverage_end=None,
                **({"include_regime_source": True} if include_regime_source else {}),
            )
            row_counts = _manifest_row_counts(manifest)
            insufficient = {
                dataset: required
                for dataset, required in normalized_requirements.items()
                if row_counts.get(dataset, 0) < required
            }
            if not insufficient:
                return encode_reference_locator(manifest)
            if attempt + 1 >= _WORKFLOW_HISTORY_PREPARE_MAX_ATTEMPTS:
                break

            # A fixed wall-clock multiplier is insufficient when the newest
            # cached bar predates ``end`` (for example after an ingestion gap).
            # Grow each deficient dataset's window from its actual row yield so
            # the frozen worker snapshot contains the workflow's full
            # evaluation window plus causal warmup.
            _expand_history_starts(
                effective_starts, end,
                {
                    dataset: (required, row_counts.get(dataset, 0))
                    for dataset, required in insufficient.items()
                },
            )

        detail = "; ".join(
            f"{symbol} {timeframe}: required {required}, got {row_counts.get((symbol, timeframe), 0)}"
            for (symbol, timeframe), required in normalized_requirements.items()
            if row_counts.get((symbol, timeframe), 0) < required
        )
        raise RuntimeError(
            "Workflow market-data snapshot is insufficient after dynamic history expansion: "
            f"{detail}"
        )


def _workflow_uses_position_context(workflow: Any) -> bool:
    return any(
        node.enabled and node.type == "feature.state_machine" and node.config.get("executionPositionContext") is not None
        for node in getattr(workflow, "nodes", ()) or ()
    )


def _workflow_uses_regime_metadata(workflow: Any) -> bool:
    """Inspect only frozen active node configuration, never market-data rows.

    Both historical runners freeze ``request.workflow_snapshot`` before their
    existing shared ``fetch_bars`` path. Legacy/disabled workflows remain free
    of calendar construction and source-frame rescans.
    """
    from ati_shared_sdk.common.strategy_semantics.regime_indicators import REGIME_NAMES

    nodes = workflow.get("nodes", []) if isinstance(workflow, Mapping) else getattr(workflow, "nodes", [])
    for node in nodes or []:
        get = node.get if isinstance(node, Mapping) else lambda key, default=None: getattr(node, key, default)
        if get("enabled", True) is not True:
            continue
        config = get("config", {})
        if not isinstance(config, Mapping):
            continue
        for item in config.get("computations", []) or []:
            if not isinstance(item, Mapping):
                continue
            implementation = item.get("implementation")
            if isinstance(implementation, Mapping) and implementation.get("name") in REGIME_NAMES:
                return True
    return False


def _explicit_adjustment_view(request: Any) -> str | None:
    view = getattr(request, "market_data_adjustment_view", None)
    if view is not None and view not in {"raw", "qfq_split", "hfq_split"}:
        raise ValueError(f"market_data_adjustment_view_invalid: {view!r}")
    return view


def _research_window_timestamp(value: Any) -> datetime:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("timezone is required")
        return stamp.astimezone(UTC)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("research_data_window_invalid: timezone-aware timestamps are required") from exc


def validate_request_research_data_window(request: Any) -> tuple[datetime, datetime] | None:
    """Validate the optional frozen, inclusive research read envelope.

    Bounds describe the allowed provider/session data, including causal warmup.
    They never move the evaluation window or reduce compiled history needs.
    Old locators without auditable query/chunk bounds are usable only by legacy
    requests, which do not carry this explicit read restriction.
    """
    execution = getattr(request, "execution", None)
    missing = object()
    value = (execution.get("researchDataWindow", missing) if isinstance(execution, Mapping)
             else getattr(execution, "researchDataWindow", missing))
    if value is missing:
        return None
    if not isinstance(value, Mapping) or set(value) != {"startTime", "endTime"}:
        raise ValueError("research_data_window_invalid: expected exactly startTime and endTime")
    lower = _research_window_timestamp(value["startTime"])
    upper = _research_window_timestamp(value["endTime"])
    if not lower < upper:
        raise ValueError("research_data_window_invalid: startTime must precede endTime")
    start = _research_window_timestamp(request.start_time)
    end = _research_window_timestamp(request.end_time)
    if not lower <= start < end <= upper:
        raise ValueError("research_data_window_violation: evaluation window is outside researchDataWindow")
    locator = getattr(request, "market_data_snapshot_locator", None)
    if locator:
        _validate_research_data_manifest(decode_reference_locator(locator), (lower, upper))
    return lower, upper


def _bounded_research_read(
    window: tuple[datetime, datetime], start: datetime, end: datetime,
) -> tuple[datetime, datetime]:
    start = max(_research_window_timestamp(start), window[0])
    end = min(_research_window_timestamp(end), window[1])
    if start > end:
        raise ValueError("research_data_window_violation: data read does not intersect researchDataWindow")
    return start, end


def research_data_read_bounds(
    request: Any, *, start: datetime, end: datetime,
) -> tuple[datetime, datetime]:
    window = validate_request_research_data_window(request)
    return _bounded_research_read(window, start, end) if window is not None else (start, end)


def _validate_research_data_manifest(
    manifest: Mapping[str, Any], window: tuple[datetime, datetime], *,
    require_frozen_bounds: bool = True,
) -> None:
    def bounds(start: Any, end: Any, label: str,
               enclosing: tuple[datetime, datetime] = window) -> tuple[datetime, datetime]:
        lower, upper = _research_window_timestamp(start), _research_window_timestamp(end)
        if not enclosing[0] <= lower <= upper <= enclosing[1]:
            raise ValueError(f"research_data_window_violation: {label} is outside its allowed data window")
        return lower, upper

    # Check the original query, not only labels added when the locator is frozen.
    query_window = bounds(manifest.get("startTime"), manifest.get("endTime"), "prepared query")
    starts, ends = manifest.get("datasetStartTimes"), manifest.get("datasetEndTimes")
    dataset_windows: dict[str, tuple[datetime, datetime]] = {}
    if require_frozen_bounds or starts is not None or ends is not None:
        if (not isinstance(starts, Mapping) or not isinstance(ends, Mapping)
                or not starts or set(starts) != set(ends)):
            raise ValueError("research_data_window_invalid: complete frozen dataset bounds are required")
        for key in starts:
            if not isinstance(key, str) or "|" not in key:
                raise ValueError("research_data_window_invalid: frozen dataset key is invalid")
            dataset_windows[key] = bounds(starts[key], ends[key], f"dataset {key}", query_window)
    references = manifest.get("references")
    if not isinstance(references, list):
        raise ValueError("research_data_window_invalid: prepared references are required")
    for reference in references:
        if not isinstance(reference, Mapping) or not isinstance(reference.get("datasetKey"), str):
            raise ValueError("research_data_window_invalid: prepared dataset reference is invalid")
        key = reference["datasetKey"]
        if require_frozen_bounds and key not in dataset_windows:
            raise ValueError(f"research_data_window_invalid: frozen dataset bounds are missing for {key}")
        metadata = reference.get("metadata")
        if not isinstance(metadata, Mapping):
            raise ValueError("research_data_window_invalid: prepared chunk bounds are required")
        # Redis decodes entire Arrow chunks before filtering rows. Reject broad
        # or unindexed chunks before that read, even if the query label fits.
        bounds(metadata.get("chunkStartTime"), metadata.get("chunkEndTime"),
               f"chunk {key}", dataset_windows.get(key, query_window))


def native_coverage_session(request: Any, *, default: str | None = None) -> str:
    try:
        return no_overnight_market_session(request, default=default)
    except ValueError as exc:
        raise ValueError("native_bar_coverage_unknown: execution.marketSession or an unambiguous original session profile is missing") from exc


async def resolve_native_bar_coverage(request: Any, cache_reader: Any, *, datasets: Sequence[tuple[str, str]],
                                     manifest: Mapping[str, Any], allow_observed: bool = False) -> list[dict[str, Any]]:
    """Certify every consumed dataset from its actual prepared payload labels."""
    from ati_shared_sdk.common.market_data.observed_coverage import ObservedCoverageAccumulator
    reader = getattr(cache_reader, "iter_timestamp_batches", None)
    if not callable(reader):
        raise ValueError("native_bar_coverage_unknown: prepared timestamp reader is unavailable")
    evidence = []
    for dataset in datasets:
        symbol, timeframe = _dataset_key(*dataset)
        key = "|".join((symbol, timeframe))
        exclusive = (manifest.get("datasetEndExclusive") or {}).get(key, manifest.get("endExclusive", False))
        if type(exclusive) is not bool:
            raise ValueError("invalid observed end-boundary semantics")
        end = request.end_time if exclusive else request.end_time + timedelta(microseconds=1)
        profile = (manifest.get("datasetProfiles") or {}).get(key) or {}
        accumulator = ObservedCoverageAccumulator(symbol=symbol, timeframe=timeframe,
            start=request.start_time, end=end, calendar=profile.get("calendar") if isinstance(profile, Mapping) else None)
        read_start = max(request.start_time, _research_window_timestamp(manifest.get("startTime")),
            _research_window_timestamp((manifest.get("datasetStartTimes") or {}).get(key, manifest.get("startTime"))))
        prepared_end = min(_research_window_timestamp(manifest.get("endTime")),
            _research_window_timestamp((manifest.get("datasetEndTimes") or {}).get(key, manifest.get("endTime"))))
        read_end = min(end, prepared_end if exclusive else prepared_end + timedelta(microseconds=1))
        if read_start < read_end:
            async for timestamps in reader(encode_reference_locator(manifest), symbol=symbol, timeframe=timeframe,
                    start=read_start, end=read_end,
                    source_version=(manifest.get("sourceDatasetVersions") or {}).get(key),
                    source_manifest=(manifest.get("sourceManifestHashes") or {}).get(key),
                    **_historical_read_options(request_historical_bar_model(request), request_historical_source_evidence(request))):
                accumulator.add_timestamps(timestamps)
        evidence.append(accumulator.finalize())
    return evidence


async def refresh_request_research_bar_coverage(
    request: Any, query_client: Any, *, datasets: Sequence[tuple[str, str]],
) -> list[dict[str, Any]] | None:
    """Rebuild this request's proof from readable data, never relabel old proof.

    The old request supplies only authorized scope/session choices. Actual coverage,
    gaps and higher-context prefix evidence come from the current query. Later
    preparation checks compare this fresh proof with this run's actual references.
    Persisted historical requests/results are not modified by this function.
    """
    from copy import copy, deepcopy
    execution = getattr(request, "execution", None)
    policy = getattr(execution, "researchBarCoveragePolicy", None)
    if policy is None:
        return None
    previous = getattr(execution, "researchSourceBarCoverage", None)
    if not isinstance(previous, list) or not previous or any(not isinstance(row, Mapping) for row in previous):
        raise ValueError("research source coverage scope is missing")
    keys = [row.get("datasetKey") for row in previous]
    required = {"|".join(_dataset_key(*dataset)) for dataset in datasets}
    if len(keys) != len(set(keys)) or not required <= set(keys):
        raise ValueError("research source coverage datasets differ from requested datasets")
    coverage_datasets = [_dataset_key(row.get("symbol", ""), row.get("timeframe", "")) for row in previous]
    if ["|".join(dataset) for dataset in coverage_datasets] != keys:
        raise ValueError("research source coverage dataset labels are invalid")
    allowed = validate_request_research_data_window(request)
    source_windows = getattr(execution, "researchContextSourceWindows", None)
    if source_windows is not None:
        if not isinstance(source_windows, Mapping):
            raise ValueError("research context source windows are invalid")
        for bounds in source_windows.values():
            if not isinstance(bounds, Mapping) or set(bounds) != {"startTime", "endTime"}:
                raise ValueError("research context source window is invalid")
            lower, upper = (_research_window_timestamp(bounds[field]) for field in ("startTime", "endTime"))
            if not lower < upper or (allowed is not None and not allowed[0] <= lower < upper <= allowed[1]):
                raise ValueError("research_data_window_violation: context coverage read leaves authorized data window")
    read_windows = getattr(execution, 'researchContextReadWindows', None)
    if read_windows is not None:
        if not isinstance(read_windows, Mapping) or not isinstance(source_windows, Mapping) or set(read_windows) != set(source_windows):
            raise ValueError('context phase read windows are incomplete')
        for key, bounds in read_windows.items():
            lower, upper = (_research_window_timestamp(bounds[field]) for field in ('startTime', 'endTime'))
            frozen = source_windows[key]
            if not _research_window_timestamp(frozen['startTime']) <= lower < upper <= min(request.end_time, _research_window_timestamp(frozen['endTime'])):
                raise ValueError('context phase read window leaves authorized source scope')
    loader = getattr(query_client, "observed_market_coverage", None)
    if not callable(loader):
        raise ValueError("current research source coverage resolver is unavailable")
    result = await loader(
        coverage_datasets, start=request.start_time, end=request.end_time,
        coverage_policy=policy,
        dataset_roles=getattr(execution, "researchDatasetRoles", None),
        source_windows=getattr(execution, "researchContextReadWindows", None) or getattr(execution, "researchContextSourceWindows", None),
        source_bindings=getattr(request, "market_data_source_bindings", None) or None,
    )
    # Validate a detached candidate. Old locators are not the new preparation;
    # all scope/clock/history checks still apply to the actual returned proof.
    candidate = copy(request)
    candidate.execution = deepcopy(execution)
    candidate.market_data_snapshot_locator = None
    actual = result.get("coverage") if isinstance(result, Mapping) else None
    if (not isinstance(actual, list) or len(actual) != len(keys)
            or any(not isinstance(row, Mapping) for row in actual)
            or {row.get("datasetKey") for row in actual} != set(keys)):
        raise ValueError("current research coverage datasets differ from requested datasets")
    candidate.execution.researchSourceBarCoverage = deepcopy(actual)
    if any(row.get('coverageRole') == 'HIGHER_CONTEXT' for row in actual):
        from ati_shared_sdk.common.market_data.coverage_contract import phase_context_evaluation_start
        candidate.execution.researchContextEvaluationStartTime = phase_context_evaluation_start({
            'startTime':request.start_time.isoformat(), 'endTime':request.end_time.isoformat(),
            'contextEvaluationStartTime':getattr(execution, 'researchContextEvaluationStartTime', None)
                or request.start_time.isoformat(),
        }, actual)
    fresh = validate_request_research_bar_coverage(candidate, datasets=datasets)
    request.execution.researchSourceBarCoverage = deepcopy(fresh)
    if any(row.get('coverageRole') == 'HIGHER_CONTEXT' for row in actual):
        request.execution.researchContextEvaluationStartTime = candidate.execution.researchContextEvaluationStartTime
    return fresh


def validate_request_research_bar_coverage(
    request: Any, *, datasets: Sequence[tuple[str, str]] | None = None,
    preserve_exact: bool = False,
) -> list[dict[str, Any]] | None:
    execution = getattr(request, "execution", None)
    policy = getattr(execution, "researchBarCoveragePolicy", None)
    if policy is None:
        return None
    raw_evidence = getattr(execution, "researchSourceBarCoverage", None)
    evidence = validate_source_bar_coverage(
        raw_evidence, policy=policy,
        start=request.start_time, end=request.end_time,
        source_windows=getattr(execution, "researchContextSourceWindows", None),
        observed_only=not preserve_exact,
    )
    from ati_shared_sdk.common.market_data.coverage_contract import context_phase_read_windows, phase_context_evaluation_start, validate_context_history, validate_coverage_roles, validate_prepared_context_history

    roles = validate_coverage_roles(evidence, getattr(execution, "researchDatasetRoles", None),
                                   primary_timeframe=getattr(request, "timeframe", None))
    requirements = getattr(execution, "researchContextHistoryRequirements", None)
    evaluation = getattr(execution, "researchContextEvaluationStartTime", None)
    validate_context_history(evidence, requirements=requirements, evaluation_start=evaluation)
    source_windows = getattr(execution, "researchContextSourceWindows", None)
    read_windows = getattr(execution, "researchContextReadWindows", None)
    expected_reads = context_phase_read_windows(evidence, source_windows, start=request.start_time, end=request.end_time)
    if read_windows != expected_reads:
        raise ValueError("context read windows differ from the deterministic frozen phase scope")
    if roles and "HIGHER_CONTEXT" in roles.values():
        expected_evaluation = phase_context_evaluation_start({
            "startTime": request.start_time.isoformat(), "endTime": request.end_time.isoformat(),
            "contextEvaluationStartTime": request.start_time.isoformat(),
        }, evidence)
        if _history_bar_timestamp({"timestamp": evaluation}) != _history_bar_timestamp({"timestamp": expected_evaluation}):
            raise ValueError("context history evaluation clock differs from the first expected primary completion")
    if datasets is not None:
        covered = {row["datasetKey"] for row in evidence}
        required = {"|".join(_dataset_key(*dataset)) for dataset in datasets}
        if not required <= covered:
            raise ValueError("exact source bar coverage is missing required workflow datasets")
    locator = getattr(request, "market_data_snapshot_locator", None)
    if locator:
        prepared = decode_reference_locator(locator)
        _validate_source_coverage_identity(evidence, prepared)
        from .observed_coverage import is_observed
        if any(not is_observed(row) for row in raw_evidence):
            _validate_frozen_coverage_identities(raw_evidence, prepared)
        validate_prepared_context_history(evidence, prepared, requirements=requirements, evaluation_start=evaluation)
        for field, expected in (("datasetRoles", roles), ("contextHistoryRequirements", requirements),
                                ("contextEvaluationStartTime", evaluation),
                                ("contextSourceWindows", source_windows), ("contextReadWindows", read_windows)):
            if roles is not None and prepared.get(field) != expected:
                raise ValueError(f"research source coverage {field} differs from the prepared locator")
    return evidence


def _validate_source_coverage_identity(
    evidence: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any],
) -> None:
    references = manifest.get("references")
    if (not isinstance(references, list) or not references
            or any(not isinstance(row, Mapping) or any(not isinstance(row.get(field), str) or not row[field]
                   for field in ("datasetKey", "redisKey", "checksum")) for row in references)):
        raise ValueError("research source bar coverage requires valid prepared references")
    declared = {row["datasetKey"] for row in references}
    if not declared <= {row["datasetKey"] for row in evidence}:
        raise ValueError("exact source bar coverage is missing prepared workflow datasets")


def _validate_frozen_coverage_identities(evidence, manifest):
    """Match declared legacy source proofs when the frozen locator supplies identities."""
    from .observed_coverage import is_observed

    covered = {row["datasetKey"]: row for row in evidence}
    for field, manifest_field in (("datasetVersion", "sourceDatasetVersions"),
                                  ("manifestHash", "sourceManifestHashes")):
        identities = manifest.get(manifest_field) or {}
        if not isinstance(identities, Mapping) or not identities.keys() <= covered.keys():
            raise ValueError("research source coverage is missing prepared source identities")
        if any(not is_observed(covered[key]) and covered[key].get(field) not in (None, value)
               for key, value in identities.items()):
            raise ValueError(f"research source coverage {field} differs from prepared source identity")


def validate_request_market_data_adjustment(request: Any) -> None:
    """Reject a frozen-view mismatch without relabeling or reacquiring old data.

    Legacy requests have no explicit view and retain their existing locator
    behavior. This identity check never substitutes for causal history checks.
    """
    validate_request_research_data_window(request)
    view = _explicit_adjustment_view(request)
    locator = getattr(request, "market_data_snapshot_locator", None)
    if view is not None and locator:
        _validate_manifest_adjustment_view(decode_reference_locator(locator), view)


def _validate_manifest_adjustment_view(manifest: Mapping[str, Any], view: str | None) -> None:
    if view is None:
        return
    actual = manifest.get("adjustmentView")
    if actual != view:
        raise ValueError(
            f"market_data_adjustment_view_mismatch: requested={view}; prepared={actual!r}"
        )
    # When service-owned evidence is present it must agree with the locator's
    # top-level label. Missing optional legacy evidence is not invented.
    evidence = manifest.get("adjustmentIdentities")
    identities = evidence.values() if isinstance(evidence, Mapping) else ()
    references = manifest.get("references") or ()
    metadata = (
        reference.get("metadata")
        for reference in references
        if isinstance(reference, Mapping)
    )
    for item in (*identities, *metadata):
        if isinstance(item, Mapping) and "adjustmentView" in item and item["adjustmentView"] != view:
            raise ValueError(
                "market_data_adjustment_view_mismatch: "
                f"requested={view}; reference={item['adjustmentView']!r}"
            )


def first_evaluation_history_coverage(
    bars: Sequence[Mapping[str, Any]],
    requirement: HistoryRequirement,
    evaluation_start: datetime,
) -> HistoryCoverageReport:
    """Validate each feature's first applicable row without filtering source bars."""
    return HistoryCoveragePlanner().first_evaluation(tuple(bars), requirement, evaluation_start)


def validate_replay_history_coverage(
    bars: Sequence[Mapping[str, Any]], requirement: HistoryRequirement,
    evaluation_start: datetime, *, symbol: str, timeframe: str,
    require_first_evaluation: bool = False,
) -> None:
    """One SDK admission policy for both runners, including recovered chunks."""
    if requirement == HistoryRequirement():
        return
    if not require_first_evaluation and first_ready_history_index(bars, requirement, evaluation_start) is not None:
        return
    report = first_evaluation_history_coverage(bars, requirement, evaluation_start)
    if report.ready:
        # Context-only sources can use their last existing causal row. The loader
        # independently requires a primary row in the executable window.
        return
    boundary = ("is not ready at the first evaluation row within researchDataWindow"
                if require_first_evaluation else "never becomes ready in the evaluation batch")
    raise HistoricalReplayCoverageInsufficient(
        f"history_coverage_insufficient: {symbol} {timeframe} {boundary}; coverage={report.as_dict()}.")


def _history_bar_timestamp(bar: Mapping[str, Any]) -> datetime:
    timestamp = bar.get("timestamp") or bar.get("time")
    if isinstance(timestamp, str):
        try:
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("history_coverage_invalid: historical bar timestamp is invalid") from exc
    if not isinstance(timestamp, datetime):
        raise ValueError("history_coverage_invalid: historical bar timestamp is missing or invalid")
    return timestamp.astimezone(UTC) if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)


def _expand_history_starts(
    starts: dict[tuple[str, str], datetime],
    end: datetime,
    insufficient: Mapping[tuple[str, str], tuple[int, int]],
    *,
    max_growth: int | None = None,
) -> None:
    """Reuse actual-yield expansion without treating a time multiplier as proof."""
    for dataset, (required, available) in insufficient.items():
        span = max(end - starts[dataset], timedelta(days=1))
        growth = 2 if available <= 0 else max(2, (required + available - 1) // available)
        if max_growth is not None:
            growth = min(growth, max_growth)
        try:
            starts[dataset] = end - span * growth
        except OverflowError as exc:
            raise ValueError("history_coverage_insufficient: history expansion exceeds supported dates") from exc


def _dataset_key(symbol: str, timeframe: str) -> tuple[str, str]:
    return symbol.strip().upper(), timeframe.strip().lower().removeprefix("bar_")


def _manifest_row_counts(manifest: Mapping[str, Any]) -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    references = manifest.get("references")
    if not isinstance(references, Sequence) or isinstance(references, (str, bytes)):
        return counts
    for reference in references:
        if not isinstance(reference, Mapping):
            continue
        symbol, separator, timeframe = str(reference.get("datasetKey") or "").partition("|")
        if not separator:
            continue
        dataset = (
            symbol.strip().upper(),
            timeframe.removeprefix("bar_").strip().lower(),
        )
        try:
            row_count = max(int(reference.get("rowCount") or 0), 0)
        except (TypeError, ValueError):
            row_count = 0
        counts[dataset] = counts.get(dataset, 0) + row_count
    return counts


def validate_request_source_bindings(request):
    from ati_shared_sdk.common.market_data.warmup_prefix import request_prefixes
    bindings = getattr(request,"market_data_source_bindings",None) or {}
    if not isinstance(bindings,Mapping):
        raise ValueError("market_data_source_binding_invalid")
    for key, binding in bindings.items():
        if (not isinstance(key,str) or key.count("|") != 1 or not isinstance(binding,Mapping)
                or set(binding) - {"sourceVersionId","datasetId"}
                or any(not isinstance(v,str) or not v.strip() for v in binding.values())):
            raise ValueError("market_data_source_binding_invalid")
    locator = getattr(request,"market_data_snapshot_locator",None)
    manifest = decode_reference_locator(locator) if locator and bindings else None
    if manifest is not None:
        _validate_bound_source_manifest(manifest,bindings)
    request_prefixes(request, manifest=manifest)
    return dict(bindings)


def _validate_bound_source_manifest(manifest,bindings):
    # Preserve the actual half-open read boundary. Catalog version/dataset IDs
    # may be absent or stale even when the authorized physical input is readable.
    # Its true profile remains in the manifest and sourceIdentityObservation;
    # request annotations must not be rewritten to masquerade as that source.
    if bindings and manifest.get("endExclusive") is not True:
        raise ValueError("market_data_source_binding_manifest_mismatch")

