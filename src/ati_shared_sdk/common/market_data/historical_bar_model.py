"""Explicit, exploratory historical bar-end timing, never observed publication proof.

The legacy registry is immutable. Dynamic IDs identify complete owner records,
but a digest is not authentication: only a trusted owner-resolution caller may
supply ``resolved_evidence``. Never populate that keyword from client or Arrow
metadata. This module checks integrity, supported semantics and wall-clock expiry;
tenant/project authorization, activation, revocation and current physical bytes
remain the owner's responsibility. No dynamic record enters a process registry.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

STRICT = "STRICT"
HISTORICAL_BAR_END_V1 = "HISTORICAL_BAR_END_V1"
HISTORICAL_SOURCE_EVIDENCE_ID = "mes-20220227-20220331-bar-end-v1"
HISTORICAL_ATTESTATION_SCHEMA = "historical-bar-attestation.v1"
HISTORICAL_OWNER_EVIDENCE_SCHEMA = "historical-owner-evidence.v1"
_DYNAMIC_ID = re.compile(r"hbe-[0-9a-f]{64}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
HISTORICAL_MODEL_FIELDS = (
    "modeledIntervalEnd", "modeledAvailableAt", "timingBasis",
    "historicalBarModelIdentity", "historicalSourceEvidenceId", "historicalSourceFile",
)
# Revision clocks are opt-in alongside the model, leaving strict v2 unchanged.
HISTORICAL_OBSERVED_FIELDS = ("revisionAvailableAt", "revision_available_at")
HISTORICAL_MODEL_LIMITATIONS = (
    "Historical final bars are modeled available at nominal interval end, not observed publication facts.",
    "Historical publication delays, revisions and raw download completeness are unverified.",
    "Missing rows remain absent; no interpolation or no-trade inference is made.",
    "Exploratory research only; ineligible for qualification, live/paper use or strategy export.",
)
_SOURCE_EVIDENCE = {
    HISTORICAL_SOURCE_EVIDENCE_ID: {
        "sourceEvidenceId": HISTORICAL_SOURCE_EVIDENCE_ID,
        "evidenceVersion": "historical-source-evidence.v1",
        "reportSha256": "30241768572924720066976f22a55137309aa43fb3aaa8108576b1b74b8c33b0",
        "importManifestSha256": "a8f8a694685a60277232edc789063c497ec6f1ad7da9e10cb92ae0507f9d1cf6",
        "contractChainSha256": "b73c15d0d054e0d2a88e32ae399e28706f99e97ee10befa90e70e1fcb73298b5",
        "symbol": "MES", "instrumentId": "future.MES",
        "timeframes": {"1m": 60, "5m": 300},
        "startTime": "2022-02-27T23:00:00+00:00",
        "endTime": "2022-03-31T21:00:00+00:00",
        "endExclusive": True,
        "logicalSchema": "market-bars.v1",
        "attributes": {"provider": "databento", "dataset": "GLBX.MDP3", "sourceSchema": "ohlcv-1m",
                       "priceAdjustment": "none", "rolloverPolicy": "expiration_utc_date"},
        "aggregation": "UTC_FLOOR_5M",
        "sourceManifestHashes": {
            "1m": "3850e2464a6d71028e8634dba55b3fd556febba1494d1b970e68d5f104a9c4a8",
            "5m": "563524da844d784cdddac156dac76cca55469ddb1eaa281410d5ec946b8128de",
        },
        "physicalFiles": {
            "bars/future.MES/bar_1m/202202_MES_1m.parquet": "ea9df89af0852419566a3e32999b87bd51a9e9055e0e65c1e0ae1c76739d65ef",
            "bars/future.MES/bar_1m/202203_MES_1m.parquet": "67bfdc0e119547f292f8887ee6e146a39c71c70e1398ccd8d428f0346a4bd722",
            "bars/future.MES/bar_5m/202202_MES_5m.parquet": "2a832cfe09626d5893ba2a1315145fd70bf691f253ca056a5ca5a9bfc6dbe408",
            "bars/future.MES/bar_5m/202203_MES_5m.parquet": "8a0508462e38b7b088a06250333d59ae60a81c13ae840b93ca829e9960c71af0",
        },
        "limitations": list(HISTORICAL_MODEL_LIMITATIONS),
    },
}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def normalize_historical_bar_model(value: Any = None) -> dict[str, str]:
    if value is None:
        return {"mode": STRICT}
    if not isinstance(value, Mapping):
        raise ValueError("historical_bar_model_requires_an_object")  # noqa: TRY004
    mode = value.get("mode")
    if mode == STRICT and set(value) == {"mode"}:
        return {"mode": STRICT}
    if mode != HISTORICAL_BAR_END_V1:
        raise ValueError("historical_bar_model_unknown_mode")
    if set(value) != {"mode", "sourceEvidenceId"}:
        raise ValueError("historical_bar_model_invalid_fields")
    evidence_id = value.get("sourceEvidenceId")
    if (not isinstance(evidence_id, str)
            or (evidence_id not in _SOURCE_EVIDENCE and not _DYNAMIC_ID.fullmatch(evidence_id))):
        raise ValueError("historical_bar_model_unregistered_source_evidence")
    return {"mode": mode, "sourceEvidenceId": evidence_id}


def is_historical_bar_model(value: Any = None) -> bool:
    return normalize_historical_bar_model(value)["mode"] == HISTORICAL_BAR_END_V1


def historical_source_evidence(value: Any, *, resolved_evidence: Any = None,
                               now: Any = None) -> dict[str, Any]:
    """Return a derived source view, not an independently resolvable authority."""
    model = normalize_historical_bar_model(value)
    if model["mode"] == STRICT:
        raise ValueError("historical_bar_model_requires_explicit_opt_in")
    key = model["sourceEvidenceId"]
    if key in _SOURCE_EVIDENCE:
        evidence = _SOURCE_EVIDENCE[key]
        if resolved_evidence is not None and resolved_evidence != evidence:
            raise ValueError("historical_bar_model_resolved_legacy_evidence_mismatch")
        return deepcopy(evidence)
    record = _resolved_owner_record(key, resolved_evidence, now=now)
    report = record["verification"]
    return {
        "sourceEvidenceId": key, "evidenceVersion": HISTORICAL_OWNER_EVIDENCE_SCHEMA,
        "reportSha256": hashlib.sha256(_canonical(report)).hexdigest(),
        "importManifestSha256": report["importManifestSha256"],
        "contractChainSha256": report["contractChainSha256"],
        "symbol": "MES", "instrumentId": "future.MES", "timeframes": {"1m": 60, "5m": 300},
        "startTime": record["startTime"], "endTime": record["endTime"], "endExclusive": True,
        "logicalSchema": "market-bars.v1", "attributes": report["attributes"],
        "aggregation": report["aggregation"]["contract"],
        "sourceManifestHashes": report["sourceManifestHashes"], "physicalFiles": report["physicalFiles"],
        "limitations": [*HISTORICAL_MODEL_LIMITATIONS, *report["limitations"]],
        # Retain the entire hash-bound wrapper, never re-hash this derived view
        # as a substitute for the owner ID.
        "ownerEvidence": record,
    }


def historical_model_identity(value: Any = None) -> str:
    model = normalize_historical_bar_model(value)
    if model["mode"] == STRICT:
        return STRICT
    if _DYNAMIC_ID.fullmatch(model["sourceEvidenceId"]):
        # The opaque ID already binds every owner fact, including scope/expiry.
        # Identity calculation is safe before resolution; use is not.
        return hashlib.sha256(_canonical({"model": model})).hexdigest()
    return hashlib.sha256(_canonical({"model": model, "sourceEvidence": historical_source_evidence(model)})).hexdigest()


def historical_timestamp(value: Any) -> datetime:
    stamp = value
    if isinstance(stamp, str):
        fractions = re.findall(r"[.,](\d{7,})", stamp)
        if any(digit != "0" for fraction in fractions for digit in fraction[6:]):
            raise ValueError("historical_bar_model_submicrosecond_timestamp")
        try:
            stamp = datetime.fromisoformat(stamp)
        except ValueError as exc:
            raise ValueError("historical_bar_model_invalid_timestamp") from exc
    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("historical_bar_model_requires_aware_timestamp")
    if getattr(stamp, "nanosecond", 0):
        raise ValueError("historical_bar_model_off_grid_timestamp")
    return stamp.astimezone(UTC)


def _resolved_owner_record(key: str, value: Any, *, now: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("historical_bar_model_resolved_evidence_required")  # noqa: TRY004
    record = deepcopy(value)
    try:
        actual = "hbe-" + hashlib.sha256(_canonical(record)).hexdigest()
    except (TypeError, ValueError) as exc:
        raise ValueError("historical_bar_model_invalid_owner_record") from exc
    if actual != key:
        raise ValueError("historical_bar_model_owner_evidence_digest_mismatch")
    fields = {"schemaVersion", "tenantId", "projectId", "bindingId", "sourceIdentity",
              "startTime", "endTime", "issuedAt", "expiresAt", "verification",
              "timingBasis", "exploratoryOnly", "qualificationEligible"}
    if (set(record) != fields or record["schemaVersion"] != HISTORICAL_OWNER_EVIDENCE_SCHEMA
            or record["timingBasis"] != HISTORICAL_BAR_END_V1
            or record["exploratoryOnly"] is not True or record["qualificationEligible"] is not False
            or any(not isinstance(record[name], str) or not record[name].strip()
                   for name in ("tenantId", "projectId", "bindingId"))):
        raise ValueError("historical_bar_model_invalid_owner_record")
    issued, expires = map(historical_timestamp, (record["issuedAt"], record["expiresAt"]))
    current = historical_timestamp(datetime.now(UTC) if now is None else now)
    if not issued <= current < expires:
        raise ValueError("historical_bar_model_owner_evidence_expired_or_not_yet_valid")
    lower, upper = map(historical_timestamp, (record["startTime"], record["endTime"]))
    if lower >= upper or any(stamp.microsecond or int(stamp.timestamp()) % 300 for stamp in (lower, upper)):
        raise ValueError("historical_bar_model_invalid_owner_window")
    report = record["verification"]
    if not isinstance(report, dict):
        raise ValueError("historical_bar_model_invalid_owner_verification")  # noqa: TRY004
    # Only the already verified importer family is implemented, not a year list.
    expected = {"status": "VERIFIED", "verifierVersion": "mes-existing-physical-verifier.v1",
                "timingBasis": HISTORICAL_BAR_END_V1, "sourceBindingId": record["bindingId"],
                "symbol": "MES", "timeframes": ["1m", "5m"], "endExclusive": True,
                "exploratoryOnly": True, "qualificationEligible": False, "exportEligible": False,
                "actualPublicationVerified": False, "calendarCompletenessVerified": False,
                "rawDownloadCompletenessVerified": False}
    if any(type(report.get(name)) is not type(expected_value) or report[name] != expected_value
           for name, expected_value in expected.items()):
        raise ValueError("historical_bar_model_invalid_owner_verification")
    if (historical_timestamp(report.get("startTime")) != lower
            or historical_timestamp(report.get("endTime")) != upper):
        raise ValueError("historical_bar_model_owner_verification_window_mismatch")
    attrs = {"provider": "databento", "dataset": "GLBX.MDP3", "sourceSchema": "ohlcv-1m",
             "priceAdjustment": "none", "rolloverPolicy": "expiration_utc_date"}
    if report.get("attributes") != attrs:
        raise ValueError("historical_bar_model_owner_provenance_mismatch")
    aggregation = report.get("aggregation")
    if (not isinstance(aggregation, dict) or aggregation.get("contract") != "UTC_FLOOR_5M"
            or type(aggregation.get("differentOHLCVRows")) is not int
            or aggregation["differentOHLCVRows"] != 0
            or type(aggregation.get("sharedLabels")) is not int or aggregation["sharedLabels"] <= 0):
        raise ValueError("historical_bar_model_owner_aggregation_mismatch")
    for name in ("importManifestSha256", "contractChainSha256"):
        if not isinstance(report.get(name), str) or not _SHA256.fullmatch(report[name]):
            raise ValueError("historical_bar_model_owner_hash_invalid")
    manifests, versions = report.get("sourceManifestHashes"), report.get("sourceDatasetVersions")
    if (not isinstance(manifests, dict) or set(manifests) != {"1m", "5m"}
            or any(not isinstance(h, str) or not _SHA256.fullmatch(h) for h in manifests.values())
            or versions != {tf: f"mdv-{h[:20]}" for tf, h in manifests.items()}
            or record["sourceIdentity"] != {
                "sourceManifestHashes": {f"MES|{tf}": h for tf, h in manifests.items()},
                "sourceDatasetVersions": {f"MES|{tf}": v for tf, v in versions.items()}}):
        raise ValueError("historical_bar_model_owner_source_identity_mismatch")
    # Exact selected partitions, not arbitrary paths from an evidence payload.
    selected = set()
    month = lower.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while month < upper:
        selected.update(f"bars/future.MES/bar_{tf}/{month:%Y%m}_MES_{tf}.parquet" for tf in ("1m", "5m"))
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    files = report.get("physicalFiles")
    if (not isinstance(files, dict) or set(files) != selected
            or any(not isinstance(h, str) or not _SHA256.fullmatch(h) for h in files.values())):
        raise ValueError("historical_bar_model_owner_physical_files_invalid")
    if (not isinstance(report.get("limitations"), list) or not report["limitations"]
            or any(not isinstance(item, str) or not item for item in report["limitations"])):
        raise ValueError("historical_bar_model_owner_limitations_required")
    return record


def validate_historical_model_window(value: Any, *, symbol: str, timeframe: str,
                                     start: Any, end: Any, resolved_evidence: Any = None,
                                     now: Any = None) -> None:
    evidence = historical_source_evidence(value, resolved_evidence=resolved_evidence, now=now)
    if symbol != evidence["symbol"] or timeframe not in evidence["timeframes"]:
        raise ValueError("historical_bar_model_unregistered_dataset")
    lower, upper = historical_timestamp(start), historical_timestamp(end)
    if not historical_timestamp(evidence["startTime"]) <= lower < upper <= historical_timestamp(evidence["endTime"]):
        raise ValueError("historical_bar_model_window_outside_attested_bounds")
    period = evidence["timeframes"][timeframe]
    if any(stamp.microsecond or int(stamp.timestamp()) % period for stamp in (lower, upper)):
        raise ValueError("historical_bar_model_partial_interval_window")


def historical_bar_attestation(value: Any, *, symbol: str, timeframe: str,
                               source_version: str, source_manifest: str,
                               resolved_evidence: Any = None, now: Any = None) -> dict[str, Any]:
    model = normalize_historical_bar_model(value)
    evidence = historical_source_evidence(model, resolved_evidence=resolved_evidence, now=now)
    expected = evidence["sourceManifestHashes"].get(timeframe)
    if (symbol != evidence["symbol"] or not expected or source_manifest != expected
            or source_version != f"mdv-{expected[:20]}"):
        raise ValueError("historical_bar_model_source_identity_mismatch")
    return {"schemaVersion": HISTORICAL_ATTESTATION_SCHEMA, "historicalBarModel": model,
            "historicalBarModelIdentity": historical_model_identity(model),
            "sourceEvidence": evidence.get("ownerEvidence", evidence),
            "datasetKey": f"{symbol}|{timeframe}", "sourceDatasetVersion": source_version,
            "sourceManifestHash": source_manifest, "timingBasis": HISTORICAL_BAR_END_V1,
            "exploratoryOnly": True, "qualificationEligible": False}


def _modeled_end(row: Mapping[str, Any], *, timeframe: str, historical_bar_model: Any,
                 resolved_evidence: Any = None, now: Any = None) -> datetime:
    evidence = historical_source_evidence(historical_bar_model, resolved_evidence=resolved_evidence, now=now)
    if timeframe not in evidence["timeframes"]:
        raise ValueError("historical_bar_model_unregistered_dataset")
    if row.get("symbol") not in (None, evidence["symbol"]):
        raise ValueError("historical_bar_model_row_symbol_mismatch")
    start = historical_timestamp(row.get("timestamp"))
    source_file = row.get("historicalSourceFile")
    expected_file = f"bars/{evidence['instrumentId']}/bar_{timeframe}/{start:%Y%m}_{evidence['symbol']}_{timeframe}.parquet"
    if source_file != expected_file or source_file not in evidence["physicalFiles"]:
        raise ValueError("historical_bar_model_row_source_file_not_attested")
    end = start + timedelta(seconds=evidence["timeframes"][timeframe])
    validate_historical_model_window(historical_bar_model, symbol=evidence["symbol"], timeframe=timeframe,
                                     start=start, end=end, resolved_evidence=resolved_evidence, now=now)
    for name in ("isClosed", "is_closed", "closed"):
        if row.get(name) is not None and row[name] is not True:
            raise ValueError("historical_bar_model_explicit_open_or_invalid_completion")
    if row.get("end") is not None and historical_timestamp(row["end"]) != end:
        raise ValueError("historical_bar_model_observed_end_conflict")
    for aliases in (("availableAt", "available_at"), HISTORICAL_OBSERVED_FIELDS):
        values = [historical_timestamp(row[name]) for name in aliases if row.get(name) is not None]
        if len(set(values)) > 1:
            raise ValueError("historical_bar_model_observed_alias_conflict")
        if any(stamp > end or stamp < start for stamp in values):
            raise ValueError("historical_bar_model_observed_delay_or_revision_conflict")
    return end


def model_historical_bar(row: Mapping[str, Any], *, timeframe: str, historical_bar_model: Any,
                         resolved_evidence: Any = None, now: Any = None) -> dict[str, Any]:
    """Owner-only projection; does not set or replace observed completion/clocks."""
    if any(name in row for name in HISTORICAL_MODEL_FIELDS if name != "historicalSourceFile"):
        raise ValueError("historical_bar_model_reserved_source_field")
    if row.get("symbol") != historical_source_evidence(historical_bar_model, resolved_evidence=resolved_evidence,
                                                     now=now)["symbol"]:
        raise ValueError("historical_bar_model_row_symbol_mismatch")
    end = _modeled_end(row, timeframe=timeframe, historical_bar_model=historical_bar_model,
                       resolved_evidence=resolved_evidence, now=now)
    for name in ("open", "high", "low", "close", "volume"):
        number = row.get(name)
        if isinstance(number, bool) or not isinstance(number, (float, int)) or not math.isfinite(number):
            raise ValueError("historical_bar_model_invalid_ohlcv")
    if row["volume"] < 0 or row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"]):
        raise ValueError("historical_bar_model_invalid_ohlcv")
    model = normalize_historical_bar_model(historical_bar_model)
    return {**row, "modeledIntervalEnd": end, "modeledAvailableAt": end,
            "timingBasis": HISTORICAL_BAR_END_V1,
            "historicalBarModelIdentity": historical_model_identity(model),
            "historicalSourceEvidenceId": model["sourceEvidenceId"]}


def validate_historical_bar_row(row: Mapping[str, Any], *, timeframe: str, historical_bar_model: Any,
                                 resolved_evidence: Any = None, now: Any = None) -> None:
    end = _modeled_end(row, timeframe=timeframe, historical_bar_model=historical_bar_model,
                       resolved_evidence=resolved_evidence, now=now)
    model = normalize_historical_bar_model(historical_bar_model)
    if (row.get("timingBasis") != HISTORICAL_BAR_END_V1
            or row.get("historicalBarModelIdentity") != historical_model_identity(model)
            or row.get("historicalSourceEvidenceId") != model["sourceEvidenceId"]
            or historical_timestamp(row.get("modeledIntervalEnd")) != end
            or historical_timestamp(row.get("modeledAvailableAt")) != end):
        raise ValueError("historical_bar_model_row_attestation_mismatch")
