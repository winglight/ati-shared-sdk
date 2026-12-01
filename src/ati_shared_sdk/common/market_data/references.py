"""Redis reader for references produced by Studio market-data query sessions."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.common.market_data.historical_bar_columns import HistoricalBarColumns
from ati_shared_sdk.common.market_data.immutable_redis_read import read_immutable_payloads
from ati_shared_sdk.common.market_data.redis_operation_diagnostics import observe_redis_operation

from ati_shared_sdk.common.market_data.historical_bar_model import HISTORICAL_MODEL_FIELDS, HISTORICAL_OBSERVED_FIELDS, historical_bar_attestation, is_historical_bar_model, normalize_historical_bar_model, validate_historical_bar_row, validate_historical_model_window
from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION, BAR_TIMING_FIELDS

_PREFIX = "studio-md-ref:v1:"
_MGET_BATCH_SIZE = 4
_TTL_COMMAND_BATCH_SIZE = 256
_PAYLOAD_KEY_PREFIX = "cloud:studio-md:query:payload:"
_TIMESTAMP_BATCH_SIZE = 8192
_REDIS_READ_TIMEOUT_SECONDS = 15.0
_BAR_PAYLOAD_MAX_BYTES = 8 * 1024 * 1024


class MarketDataReferenceError(ValueError):
    """Invalid or unavailable cached evidence, never a missing market bar."""


def _validate_regime_projection(schema: Any) -> None:
    """New source evidence requires its checksum-covered optional capability.

    The ordinary v2 timing projection remains fully readable for old tasks.
    Stored lookalike columns or a changed caller flag cannot upgrade old bytes.
    """
    from ati_shared_sdk.common.market_data.read_semantics import BAR_REGIME_PROJECTION_VERSION, BAR_REGIME_SOURCE_FIELDS
    metadata = schema.metadata or {}
    if metadata.get(b"ati.regime_projection") != BAR_REGIME_PROJECTION_VERSION.encode():
        raise MarketDataReferenceError("prepared market-data regime source projection is unavailable")
    try:
        fields = json.loads(metadata.get(b"ati.requested_fields", b"null"))
    except (TypeError, ValueError, UnicodeDecodeError):
        fields = None
    if not isinstance(fields, list) or not all(isinstance(field, str) for field in fields) or not set(BAR_REGIME_SOURCE_FIELDS).issubset(fields):
        raise MarketDataReferenceError("prepared market-data regime source projection is incomplete")


def _attestation_scope(value):
    if not isinstance(value, Mapping):
        return value
    return {key: item for key, item in value.items()
            if key not in {"sourceDatasetVersion", "sourceManifestHash"}}


def _validate_historical_manifest(manifest: Mapping[str, Any], historical_bar_model: Any, *, resolved_evidence: Any = None) -> dict[str, Any]:
    try:
        model = normalize_historical_bar_model(historical_bar_model)
        recorded = normalize_historical_bar_model(manifest.get("historicalBarModel"))
        attestations = manifest.get("historicalBarAttestations") or {}
        references = manifest.get("references") or []
        if not is_historical_bar_model(model):
            if (is_historical_bar_model(recorded) or attestations
                    or any(isinstance(item, Mapping) and (item.get("metadata") or {}).get("historicalBarAttestation")
                           for item in references)):
                raise ValueError("historical_bar_model_explicit_opt_in_required")
            return {}
        if recorded != model or not isinstance(attestations, Mapping) or not attestations:
            raise ValueError("historical_bar_model_manifest_attestation_missing_or_mixed")
        if (manifest.get("adjustmentView") != "raw" or manifest.get("endExclusive") is not True):
            raise ValueError("historical_bar_model_requires_complete_pinned_raw_reference")
        from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
        _validate_manifest_read_semantics(manifest, required_version=BAR_READ_SEMANTICS_VERSION)
        keys = _declared_dataset_keys(manifest)
        if not keys or set(attestations) != keys:
            raise ValueError("historical_bar_model_manifest_dataset_mismatch")
        expected = {}
        for key in keys:
            symbol, timeframe = key.split("|")
            expected[key] = historical_bar_attestation(model, symbol=symbol, timeframe=timeframe,
                source_version=(manifest.get("sourceDatasetVersions") or {}).get(key),
                source_manifest=(manifest.get("sourceManifestHashes") or {}).get(key), resolved_evidence=resolved_evidence)
            if _attestation_scope(attestations[key]) != _attestation_scope(expected[key]):
                raise ValueError("historical_bar_model_manifest_attestation_mismatch")
            lower = (manifest.get("datasetStartTimes") or {}).get(key, manifest.get("startTime"))
            upper = (manifest.get("datasetEndTimes") or {}).get(key, manifest.get("endTime"))
            validate_historical_model_window(model, symbol=symbol, timeframe=timeframe, start=lower, end=upper, resolved_evidence=resolved_evidence)
        for reference in references:
            if (not isinstance(reference, Mapping) or reference.get("datasetKey") not in expected
                    or _attestation_scope((reference.get("metadata") or {}).get("historicalBarAttestation")) != _attestation_scope(expected.get(reference.get("datasetKey")))):
                raise ValueError("historical_bar_model_reference_attestation_mismatch")
            metadata = reference["metadata"]
            attestation = expected[reference["datasetKey"]]
            checksum = reference.get("checksum")
            if (type(reference.get("rowCount")) is not int or reference["rowCount"] <= 0
                    or not isinstance(checksum, str) or re.fullmatch(r"[0-9a-f]{64}", checksum) is None
                    or reference.get("redisKey") != _PAYLOAD_KEY_PREFIX + checksum):
                raise ValueError("historical_bar_model_reference_source_or_payload_mismatch")
        return expected
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise MarketDataReferenceError(f"invalid historical bar model reference: {exc}") from exc


def validate_reference_historical_model(locator: str | None, *, historical_bar_model: Any = None, resolved_evidence: Any = None) -> dict[str, Any]:
    """Validate a frozen locator; actual bytes must still pass the reader checks."""
    manifest = _decode_locator(locator)
    _validate_historical_manifest(manifest, historical_bar_model, resolved_evidence=resolved_evidence)
    return manifest


def _validate_historical_arrow(schema: Any, expected: dict[str, Any] | None) -> None:
    metadata = schema.metadata or {}
    encoded = metadata.get(b"ati.historical_bar_attestation")
    if expected is None:
        if encoded is not None or any(name in schema.names for name in HISTORICAL_MODEL_FIELDS):
            raise MarketDataReferenceError("historical bar model requires explicit opt-in; strict reader rejects modeled payload")
        return
    try:
        from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
        _validate_arrow_read_semantics(schema, required_version=BAR_READ_SEMANTICS_VERSION)
        if len(schema.names) != len(set(schema.names)):
            raise ValueError("historical_bar_model_arrow_duplicate_fields")
        attestation = json.loads(encoded) if encoded is not None else None
        fields = json.loads(metadata.get(b"ati.requested_fields", b"null"))
        if attestation != expected:
            raise ValueError("historical_bar_model_arrow_attestation_mismatch")
        if (not isinstance(fields, list) or not all(isinstance(name, str) for name in fields)
                or not {*BAR_TIMING_FIELDS, *HISTORICAL_MODEL_FIELDS, *HISTORICAL_OBSERVED_FIELDS}.issubset(fields)
                or not set(HISTORICAL_MODEL_FIELDS).issubset(schema.names)):
            raise ValueError("historical_bar_model_arrow_projection_incomplete")
        for name in ("timestamp", "modeledIntervalEnd", "modeledAvailableAt"):
            if getattr(schema.field(name).type, "tz", None) != "UTC":
                raise ValueError("historical_bar_model_arrow_clock_requires_utc")
    except (ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
        raise MarketDataReferenceError(f"invalid historical bar model Arrow payload: {exc}") from exc


def encode_reference_locator(manifest: dict[str, Any]) -> str:
    payload = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode()
    return _PREFIX + base64.urlsafe_b64encode(payload).decode()


def decode_reference_locator(locator: str | None) -> dict[str, Any]:
    """Decode a locator for services that need to persist its checksum manifest."""

    return _decode_locator(locator)


def validate_reference_read_semantics(
    locator: str | None, *, required_version: str,
) -> dict[str, Any]:
    """Validate declarations before reusing a frozen locator.

    The reader separately validates each actual Arrow schema before decoding
    rows. A caller-supplied top-level version cannot certify older payloads.
    Legacy clients may omit this check; current backtests must opt in.
    """
    manifest = _decode_locator(locator)
    _validate_manifest_read_semantics(manifest, required_version=required_version)
    return manifest


def _validate_manifest_read_semantics(manifest: Mapping[str, Any], *, required_version: str) -> None:
    if not isinstance(required_version, str) or not required_version:
        raise ValueError("required market-data read semantics version must be nonempty")
    if manifest.get("readSemanticsVersion") != required_version:
        raise MarketDataReferenceError(
            f"prepared market-data read semantics mismatch in manifest: require {required_version}; "
            "create a new historical-data preparation; frozen references cannot be rebound"
        )
    references = manifest.get("references")
    if not isinstance(references, list):
        raise MarketDataReferenceError("prepared market-data read semantics require a references list")
    if not references:
        keys = _declared_dataset_keys(manifest)
        if not keys or any(_confirmed_empty_dataset_window(manifest, key) is None for key in keys):
            raise MarketDataReferenceError("prepared market-data read semantics require references or confirmed complete zero-row evidence")
    for reference in references:
        metadata = reference.get("metadata") if isinstance(reference, Mapping) else None
        if not isinstance(metadata, Mapping) or metadata.get("readSemanticsVersion") != required_version:
            raise MarketDataReferenceError(
                f"prepared market-data read semantics mismatch in reference: require {required_version}"
            )


def _declared_dataset_keys(manifest: Mapping[str, Any]) -> set[str]:
    datasets = manifest.get("datasets")
    if not isinstance(datasets, list):
        return set()
    keys = set()
    for dataset in datasets:
        if (not isinstance(dataset, (list, tuple)) or len(dataset) != 2
                or not all(isinstance(value, str) and value.strip() and "|" not in value for value in dataset)):
            return set()
        keys.add(f"{dataset[0].strip().upper()}|{dataset[1].strip().lower().removeprefix('bar_')}")
    return keys


def _confirmed_empty_dataset_window(
    manifest: Mapping[str, Any], dataset_key: str,
) -> tuple[datetime, datetime, bool] | None:
    """An empty list alone never proves an empty source window."""
    counts, references = manifest.get("datasetRowCounts"), manifest.get("references")
    if (manifest.get("referencePreparationComplete") is not True
            or dataset_key not in _declared_dataset_keys(manifest)
            or not isinstance(counts, Mapping) or type(counts.get(dataset_key)) is not int
            or counts[dataset_key] != 0 or not isinstance(references, list)
            or any(not isinstance(item, Mapping) or item.get("datasetKey") == dataset_key for item in references)):
        return None
    for field in ("sourceDatasetVersions", "sourceManifestHashes"):
        identities = manifest.get(field)
        if (not isinstance(identities, Mapping) or not isinstance(identities.get(dataset_key), str)
                or not identities[dataset_key].strip()):
            return None
    try:
        lower, upper = _coverage_timestamp(manifest.get("startTime")), _coverage_timestamp(manifest.get("endTime"))
        for field, is_start in (("datasetStartTimes", True), ("datasetEndTimes", False)):
            bounds = manifest.get(field)
            if bounds is not None:
                if not isinstance(bounds, Mapping) or dataset_key not in bounds:
                    return None
                boundary = _coverage_timestamp(bounds[dataset_key])
                lower, upper = (max(lower, boundary), upper) if is_start else (lower, min(upper, boundary))
        end_exclusive = manifest.get("endExclusive", False)
        per_dataset = manifest.get("datasetEndExclusive")
        if per_dataset is not None:
            if not isinstance(per_dataset, Mapping) or dataset_key not in per_dataset:
                return None
            end_exclusive = per_dataset[dataset_key]
        if not isinstance(end_exclusive, bool):
            return None
        return (lower, upper, end_exclusive) if lower < upper else None
    except (TypeError, ValueError, OverflowError):
        return None


def _validate_arrow_read_semantics(schema: Any, *, required_version: str) -> None:
    metadata = schema.metadata or {}
    if metadata.get(b"ati.read_semantics") != required_version.encode():
        raise MarketDataReferenceError(
            f"prepared market-data read semantics mismatch in Arrow payload: require {required_version}"
        )
    try:
        fields = json.loads(metadata.get(b"ati.requested_fields", b"null"))
    except (ValueError, TypeError, UnicodeDecodeError):
        fields = None
    if (not isinstance(fields, list) or not all(isinstance(field, str) for field in fields)
            or not set(BAR_TIMING_FIELDS).issubset(fields)):
        raise MarketDataReferenceError(
            "prepared market-data timing projection is incomplete in Arrow payload; "
            "current historical bars require all completion and availability fields"
        )


def reference_content_fingerprint(locator: str | None) -> str:
    """Identify immutable market data without including ephemeral Redis keys."""
    manifest = _decode_locator(locator)
    references = sorted(
        (
            str(item.get("datasetKey") or ""),
            str(item.get("checksum") or ""),
        )
        for item in manifest.get("references", [])
        if isinstance(item, dict)
    )
    stable = {
        "references": references,
        "startTime": manifest.get("startTime"),
        "endTime": manifest.get("endTime"),
        "datasetStartTimes": manifest.get("datasetStartTimes"),
        "adjustmentView": manifest.get("adjustmentView"),
    }
    if manifest.get("dailyClockOwnerReceipt") is not None:
        stable["dailyClockOwnerReceipt"] = manifest["dailyClockOwnerReceipt"]
        stable["dailyClockProjectionVersion"] = manifest.get("dailyClockProjectionVersion")
    if manifest.get("warmupSourcePrefixes"):
        # Independent context source identities must not collide with a main-only
        # signal cache. Ephemeral locator/Redis keys remain outside this identity.
        stable["warmupSourcePrefixes"] = {
            key: {field: item.get(field) for field in (
                "schemaVersion", "binding", "mainBinding", "scoreStartTime", "scoreEndTime",
                "requiredBars", "sourceIdentity", "contentFingerprint", "firstEvaluationTime",
            )} for key, item in manifest["warmupSourcePrefixes"].items()
        }
    if is_historical_bar_model(manifest.get("historicalBarModel")):
        stable["historicalBarModel"] = manifest["historicalBarModel"]
        stable["historicalBarAttestations"] = manifest.get("historicalBarAttestations")
    payload = json.dumps(stable, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()


class StudioMarketDataReferenceReader:
    def __init__(
        self,
        redis_manager: RedisClientManager,
        *,
        ttl_seconds: int = 30 * 24 * 60 * 60,
    ) -> None:
        self._redis_manager = redis_manager
        self._ttl_seconds = max(24 * 60 * 60, int(ttl_seconds))

    @property
    def prepared_payload_ttl_seconds(self) -> int:
        return self._ttl_seconds

    async def iter_prepared_arrow(self, sources) -> AsyncIterator[bytes]:
        """Read ordered immutable chunks for the Rust Arrow decoder."""
        client = await self._redis_manager.get_client()
        for source in sources:
            keys = [chunk["key"] for chunk in source["chunks"]]
            for offset in range(0, len(keys), _MGET_BATCH_SIZE):
                batch = keys[offset:offset + _MGET_BATCH_SIZE]
                payloads = await observe_redis_operation(
                    asyncio.wait_for(read_immutable_payloads(client, batch, many=True), timeout=_REDIS_READ_TIMEOUT_SECONDS),
                    operation="MGET_BUDGET",
                )
                if not isinstance(payloads, (list, tuple)) or len(payloads) != len(batch):
                    raise MarketDataReferenceError("prepared Arrow Redis response is incomplete")
                for payload in payloads:
                    if not isinstance(payload, bytes):
                        raise MarketDataReferenceError(f"prepared market-data payload expired: {source['symbol']}|{source['timeframe']}")
                    if not 0 < len(payload) <= _BAR_PAYLOAD_MAX_BYTES:
                        raise MarketDataReferenceError("invalid prepared Arrow payload size")
                    yield payload

    async def renew_prepared_arrow(self, sources) -> None:
        client = await self._redis_manager.get_client()
        keys = list(dict.fromkeys(chunk["key"] for source in sources for chunk in source["chunks"]))
        await _renew_payload_keys(client, keys, self._ttl_seconds)

    async def iter_bar_batches(
        self, locator: str | None, *, symbol: str, timeframe: str,
        start: datetime, end: datetime, source_version: str, source_manifest: str,
        batch_size: int = _TIMESTAMP_BATCH_SIZE,
        historical_bar_model: Any = None, resolved_evidence: Any = None,
        strict_event_evidence: bool = False,
        microstructure_adapter: Any = None,
        daily_clock_owner_ref: str | None = None,
        columnar: bool = False,
    ) -> AsyncIterator[list[dict[str, Any]] | HistoricalBarColumns]:
        """Pinned, complete, end-exclusive OHLCV reads; exhaust before certifying.

        At most four shared payloads per MGET and 8192 decoded rows per batch.
        Transport retries repeat only the same pinned keys; no fallback, new cache
        keys, or prefix replay between batches.

        The columnar option returns bounded Arrow slices for plain OHLCV sources.
        """
        previous = None
        async for batch in self._iter_coverage_batches(
            locator, symbol=symbol, timeframe=timeframe, start=start, end=end,
            source_version=source_version, source_manifest=source_manifest,
            daily_clock_owner_ref=daily_clock_owner_ref,
            batch_size=batch_size, include_bars=True, microstructure_adapter=microstructure_adapter, historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence,
            columnar=columnar and not strict_event_evidence,
        ):
            if isinstance(batch, HistoricalBarColumns):
                if previous is not None and batch.first <= previous:
                    raise MarketDataReferenceError("prepared bars are duplicated or unordered across chunks")
                previous = batch.last
                yield batch
                continue
            for row in batch:
                if microstructure_adapter is not None:
                    from ati_shared_sdk.common.microstructure_features import MicrostructureAdapter, validate_source_bar, required_source_fields
                    adapter = MicrostructureAdapter.model_validate(microstructure_adapter)
                    validate_source_bar(row, symbol=symbol, source_contract=adapter.source_contract,
                                        required_fields=required_source_fields(adapter.feature_ids))
                if strict_event_evidence:
                    # Dataset identity is checksum/manifest pinned above. A
                    # timeframe absent from the source can use that identity;
                    # an explicit conflicting source value must never be lost.
                    from ati_shared_sdk.common.ivu_direction_adapter import validate_source_bar
                    validate_source_bar({"timeframe": timeframe.lower().removeprefix("bar_"), **row}, symbol=symbol.upper())
                stamp = row["timestamp"]
                if previous is not None and stamp <= previous:
                    raise MarketDataReferenceError("prepared bars are duplicated or unordered across chunks")
                previous = stamp
                if row.get("symbol") and str(row["symbol"]).upper() != symbol.upper():
                    raise MarketDataReferenceError("prepared bar symbol differs from its dataset")
                row["symbol"] = symbol.upper()
                row["timeframe"] = timeframe.lower().removeprefix("bar_")
                row["time"] = stamp
            yield batch

    async def iter_timestamp_batches(
        self, locator: str | None, *, symbol: str, timeframe: str,
        start: datetime, end: datetime, source_version: str, source_manifest: str,
        batch_size: int = _TIMESTAMP_BATCH_SIZE,
        historical_bar_model: Any = None, resolved_evidence: Any = None,
    ) -> AsyncIterator[list[datetime]]:
        """Read bounded source labels, preserving legacy scoring semantics."""
        async for batch in self._iter_coverage_batches(
            locator, symbol=symbol, timeframe=timeframe, start=start, end=end,
            source_version=source_version, source_manifest=source_manifest, batch_size=batch_size,
            historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence,
        ):
            yield batch

    async def iter_timing_batches(
        self, locator: str | None, *, symbol: str, timeframe: str,
        start: datetime, end: datetime, source_version: str, source_manifest: str,
        batch_size: int = _TIMESTAMP_BATCH_SIZE,
        historical_bar_model: Any = None, resolved_evidence: Any = None,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Read native-context clocks through the same pinned Redis Arrow path.

        Exhaust this iterator before using any evidence. Manifest, reference,
        checksum-covered schema, projection, row counts and bounds are checked;
        no OHLC columns are decoded and no second payload cache is created.
        """
        async for batch in self._iter_coverage_batches(
            locator, symbol=symbol, timeframe=timeframe, start=start, end=end,
            source_version=source_version, source_manifest=source_manifest, batch_size=batch_size,
            historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence,
            include_timing=True,
        ):
            yield batch

    async def iter_session_timing_batches(
        self, locator: str | None, *, symbol: str, timeframe: str,
        start: datetime, end: datetime, source_version: str, source_manifest: str,
        batch_size: int = _TIMESTAMP_BATCH_SIZE,
        historical_bar_model: Any = None, resolved_evidence: Any = None,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Read exact replay clocks without requiring unrelated native-context provenance.

        Preserve pinned source, complete end-exclusive read, schema/projection,
        checksum and full iterator checks. Only the opt-in context-source column
        is not required for ordinary exact-session datasets.
        """
        async for batch in self._iter_coverage_batches(
            locator, symbol=symbol, timeframe=timeframe, start=start, end=end,
            source_version=source_version, source_manifest=source_manifest, batch_size=batch_size,
            historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence,
            include_timing=True, require_context_source=False,
        ):
            yield batch

    async def _iter_coverage_batches(
        self, locator: str | None, *, symbol: str, timeframe: str,
        start: datetime, end: datetime, source_version: str, source_manifest: str,
        batch_size: int, include_timing: bool = False, include_bars: bool = False,
        require_context_source: bool = True, historical_bar_model: Any = None, resolved_evidence: Any = None,
        microstructure_adapter: Any = None,
        daily_clock_owner_ref: str | None = None,
        columnar: bool = False,
    ) -> AsyncIterator[list[Any] | HistoricalBarColumns]:
        import pyarrow as pa

        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("timestamp batch size must be a positive integer")
        batch_size = min(batch_size, _TIMESTAMP_BATCH_SIZE)
        try:
            manifest = _decode_locator(locator)
            from ati_shared_sdk.common.market_data.daily_clock_transport import manifest_owner, validate_clock_rows, DAILY_CLOCK_FIELDS
            daily_owner = manifest_owner(manifest, symbol=symbol, timeframe=timeframe, start=start, end=end, owner_ref=daily_clock_owner_ref)
            model_attestations = _validate_historical_manifest(manifest, historical_bar_model, resolved_evidence=resolved_evidence)
            if include_timing or include_bars:
                from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
                _validate_manifest_read_semantics(manifest, required_version=BAR_READ_SEMANTICS_VERSION)
                if (manifest.get("endExclusive") is not True):
                    raise ValueError("native context timing references require a complete pinned end-exclusive read")
            start_utc, end_utc = _coverage_timestamp(start), _coverage_timestamp(end)
            dataset_key = f"{symbol.strip().upper()}|{timeframe.strip().lower().removeprefix('bar_')}"
            references = _coverage_references(
                manifest, dataset_key=dataset_key, start=start_utc, end=end_utc,
                source_version=source_version, source_manifest=source_manifest,
            )
            if include_bars:
                if (not source_version or not source_manifest
                        or (manifest.get("sourceDatasetVersions") or {}).get(dataset_key) != source_version
                        or (manifest.get("sourceManifestHashes") or {}).get(dataset_key) != source_manifest):
                    raise ValueError("prepared reference source identity mismatch")
                for reference in references:
                    metadata = reference["metadata"]
                    if (metadata.get("sourceDatasetVersion"), metadata.get("sourceManifestHash")) != (source_version, source_manifest):
                        raise ValueError("prepared chunk source identity mismatch")
        except (ValueError, TypeError, AttributeError) as exc:
            raise MarketDataReferenceError(f"invalid prepared timestamp reference: {exc}") from exc
        if not references:
            return
        client = await self._redis_manager.get_client()
        for offset in range(0, len(references), _MGET_BATCH_SIZE):
            reference_batch = references[offset : offset + _MGET_BATCH_SIZE]
            keys = [item["redisKey"] for item in reference_batch]
            payloads = await observe_redis_operation(
                asyncio.wait_for(read_immutable_payloads(client, keys, many=True), timeout=_REDIS_READ_TIMEOUT_SECONDS),
                operation='MGET_BUDGET')
            if not isinstance(payloads, (list, tuple)) or len(payloads) != len(reference_batch):
                raise MarketDataReferenceError("prepared timestamp Redis response is incomplete")
            for reference, payload in zip(reference_batch, payloads, strict=True):
                if not isinstance(payload, bytes):
                    raise MarketDataReferenceError(f"prepared market-data payload expired: {dataset_key}")
                if include_bars and len(payload) > _BAR_PAYLOAD_MAX_BYTES:
                    raise MarketDataReferenceError("prepared bar payload exceeds the 8 MiB limit")
                if hashlib.sha256(payload).hexdigest() != reference["checksum"]:
                    raise MarketDataReferenceError(f"prepared market-data payload checksum mismatch: {dataset_key}")
                try:
                    # Reading the schema does not materialize record batches.
                    with pa.ipc.open_stream(payload) as schema_reader:
                        schema = schema_reader.schema
                    _validate_historical_arrow(schema, model_attestations.get(dataset_key))
                    if microstructure_adapter is not None:
                        from ati_shared_sdk.common.market_data.read_semantics import microstructure_projection, MICROSTRUCTURE_PROJECTION_VERSION
                        required = set(microstructure_projection(microstructure_adapter))
                        metadata = schema.metadata or {}
                        requested = json.loads(metadata.get(b"ati.requested_fields", b"null"))
                        if (metadata.get(b"ati.microstructure_projection") != MICROSTRUCTURE_PROJECTION_VERSION.encode()
                                or not isinstance(requested, list) or not required.issubset(requested)
                                or not required.issubset(schema.names)):
                            raise ValueError("microstructure_checksum_covered_projection_missing")
                    timestamp_index = schema.get_field_index("timestamp")
                    if timestamp_index < 0 or not pa.types.is_timestamp(schema.field(timestamp_index).type):
                        raise ValueError("payload requires one typed timestamp column")
                    selected_indices = [timestamp_index]
                    if include_timing or include_bars or model_attestations:
                        from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
                        _validate_arrow_read_semantics(schema, required_version=BAR_READ_SEMANTICS_VERSION)
                        if len(schema.names) != len(set(schema.names)):
                            raise ValueError("native context timing payload contains duplicate field names")
                        from ati_shared_sdk.common.market_data.read_semantics import BAR_CONTEXT_SOURCE_FIELDS
                        fields = json.loads((schema.metadata or {}).get(b"ati.requested_fields", b"null"))
                        if require_context_source and not model_attestations and not set(BAR_CONTEXT_SOURCE_FIELDS).issubset(fields):
                            raise ValueError("native context source semantics projection is incomplete in Arrow payload")
                        if schema.field(timestamp_index).type.tz != "UTC":
                            raise ValueError("native context requires typed UTC source labels")
                        selected_indices = [index for index, name in enumerate(schema.names)
                                            if name == "timestamp" or name in (*BAR_TIMING_FIELDS, *BAR_CONTEXT_SOURCE_FIELDS,
                                                *HISTORICAL_MODEL_FIELDS, *HISTORICAL_OBSERVED_FIELDS)]
                    if daily_owner is not None:
                        fields = json.loads((schema.metadata or {}).get(b"ati.requested_fields", b"null"))
                        if not isinstance(fields,list) or not set(DAILY_CLOCK_FIELDS).issubset(fields) or not set(DAILY_CLOCK_FIELDS).issubset(schema.names):
                            raise ValueError("daily_clock_checksum_covered_projection_missing")
                    options = pa.ipc.IpcReadOptions(included_fields=None if include_bars or daily_owner is not None else selected_indices)
                    numeric_fields = ("open", "high", "low", "close", "volume")
                    bare_columns = (
                        columnar and include_bars and daily_owner is None and not model_attestations
                        and microstructure_adapter is None and set(schema.names) == {"timestamp", *numeric_fields}
                        and all(pa.types.is_float64(schema.field(name).type) for name in numeric_fields[:-1])
                        and (pa.types.is_float64(schema.field("volume").type) or pa.types.is_integer(schema.field("volume").type))
                    )
                    if bare_columns:
                        import numpy as np

                        bounds = np.array([start_utc.replace(tzinfo=None), end_utc.replace(tzinfo=None)], dtype="datetime64[us]")
                    count = 0
                    previous = None
                    minimum = maximum = None
                    with pa.ipc.open_stream(payload, options=options) as reader:
                        for record_batch in reader:
                            count += record_batch.num_rows
                            column = record_batch.column(record_batch.schema.get_field_index("timestamp"))
                            if column.null_count:
                                raise ValueError("payload contains null timestamps")
                            for first in range(0, len(column), batch_size):
                                if bare_columns:
                                    record_slice = record_batch.slice(first, batch_size)
                                    stamps = column.slice(first, batch_size)
                                    labels = stamps.to_numpy(zero_copy_only=True)
                                    lower, upper = _utc(stamps[0].as_py()), _utc(stamps[-1].as_py())
                                    if ((previous is not None and lower <= previous)
                                            or np.any(labels[1:] <= labels[:-1])):
                                        raise ValueError("payload labels are duplicated or unordered")
                                    previous = maximum = upper
                                    minimum = lower if minimum is None else minimum
                                    left, right = labels.searchsorted(bounds)
                                    if right > left:
                                        yield HistoricalBarColumns(
                                            record_slice.slice(int(left), int(right - left)),
                                            _utc(stamps[int(left)].as_py()), _utc(stamps[int(right) - 1].as_py()),
                                        )
                                    continue
                                values = [_utc(stamp) for stamp in column.slice(first, batch_size).to_pylist()]
                                if include_bars:
                                    for stamp in values:
                                        if previous is not None and stamp <= previous:
                                            raise ValueError("payload labels are duplicated or unordered")
                                        previous = stamp
                                if values:
                                    lower, upper = min(values), max(values)
                                    minimum = lower if minimum is None else min(minimum, lower)
                                    maximum = upper if maximum is None else max(maximum, upper)
                                if include_timing or include_bars or model_attestations or daily_owner is not None:
                                    rows = record_batch.slice(first, batch_size).to_pylist()
                                    if daily_owner is not None:
                                        rows = validate_clock_rows(rows,daily_owner)
                                    if dataset_key in model_attestations:
                                        for row in rows:
                                            validate_historical_bar_row(row, timeframe=timeframe,
                                                                        historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence)
                                    selected = [({**row, "timestamp": stamp} if include_timing or include_bars else stamp)
                                                for row, stamp in zip(rows, values, strict=True) if start_utc <= stamp < end_utc]
                                else:
                                    selected = [stamp for stamp in values if start_utc <= stamp < end_utc]
                                if selected:
                                    yield selected
                    if count != reference["rowCount"]:
                        raise ValueError("payload row count does not match its reference")
                    metadata = reference["metadata"]
                    for field, actual in (("chunkStartTime", minimum), ("chunkEndTime", maximum)):
                        if metadata.get(field) is not None and _coverage_timestamp(metadata[field]) != actual:
                            raise ValueError("payload timestamp bounds do not match its reference")
                except (ValueError, TypeError, OverflowError, pa.ArrowException) as exc:
                    raise MarketDataReferenceError(f"invalid prepared timestamp payload: {dataset_key}: {exc}") from exc
            # Renew the existing shared payload keys, with bounded pipeline
            # state as well as bounded reads. Never create a second bar cache.
            pipe = client.pipeline(transaction=False)
            for key in keys:
                pipe.expire(key, self._ttl_seconds)
            await observe_redis_operation(asyncio.wait_for(pipe.execute(), timeout=_REDIS_READ_TIMEOUT_SECONDS),
                                          operation='PAYLOAD_TTL_PIPELINE')

    async def read_bars(
        self,
        locator: str | None,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        first_at_or_after: datetime | None = None,
        required_read_semantics_version: str | None = None,
        include_regime_metadata: bool = False,
        historical_bar_model: Any = None, resolved_evidence: Any = None,
        confirm_historical_closure: bool = False,
    ) -> list[dict[str, Any]]:
        # Keep service startup and non-market-data research endpoints independent
        # from the heavyweight Arrow runtime. The reader still fails immediately
        # when bar payload decoding is actually requested without the dependency.
        import pyarrow as pa

        manifest = _decode_locator(locator)
        from ati_shared_sdk.common.market_data.daily_clock_transport import manifest_owner, validate_clock_rows, DAILY_CLOCK_FIELDS
        daily_owner = manifest_owner(manifest,symbol=symbol,timeframe=timeframe,start=start,end=end)
        model_attestations = _validate_historical_manifest(manifest, historical_bar_model, resolved_evidence=resolved_evidence)
        if required_read_semantics_version is not None:
            _validate_manifest_read_semantics(manifest, required_version=required_read_semantics_version)
        dataset_key = f"{symbol.strip().upper()}|{timeframe.strip().lower().removeprefix('bar_')}"
        dataset_references = [
            item
            for item in manifest.get("references", [])
            if item.get("datasetKey") == dataset_key
        ]
        if model_attestations:
            lower = _coverage_timestamp((manifest.get("datasetStartTimes") or {}).get(dataset_key, manifest.get("startTime")))
            upper = _coverage_timestamp((manifest.get("datasetEndTimes") or {}).get(dataset_key, manifest.get("endTime")))
            if not lower <= _coverage_timestamp(start) <= _coverage_timestamp(end) <= upper:
                raise MarketDataReferenceError("historical bar model read window is outside the prepared source window")
        if not dataset_references:
            if required_read_semantics_version is not None or model_attestations:
                empty_window = _confirmed_empty_dataset_window(manifest, dataset_key)
                if (empty_window is not None
                        and empty_window[0] <= _coverage_timestamp(start) <= _coverage_timestamp(end) <= empty_window[1]
                        and not (empty_window[2] and _coverage_timestamp(end) == empty_window[1])):
                    return []
            raise ValueError(f"prepared market-data reference is missing: {dataset_key}")
        references = [
            item
            for item in dataset_references
            if _reference_overlaps(item, start=start, end=end)
        ]
        if model_attestations:
            try:
                references.sort(key=lambda item: _coverage_timestamp(item["metadata"]["chunkStartTime"]))
                for left, right in pairwise(references):
                    if _coverage_timestamp(left["metadata"]["chunkEndTime"]) >= _coverage_timestamp(right["metadata"]["chunkStartTime"]):
                        raise ValueError("overlapping model chunks")
            except (ValueError, TypeError, KeyError) as exc:
                raise MarketDataReferenceError(f"invalid historical bar model chunk bounds: {exc}") from exc
        if not references:
            return []
        # Warmup preparation needs the causal prefix and its first evaluation
        # row, not every future replay chunk. Only use indexed early stopping
        # when every chunk has a valid start; old/unindexed locators keep the
        # conservative full-read behavior.
        chunk_starts: list[datetime] = []
        boundary = _utc(first_at_or_after) if first_at_or_after is not None else None
        if boundary is not None:
            try:
                indexed: list[tuple[datetime, dict[str, Any]]] = []
                for item in references:
                    value = _parse_utc(item.get("metadata", {}).get("chunkStartTime"))
                    if value is None:
                        raise ValueError("chunk start is unavailable")
                    indexed.append((value, item))
                indexed.sort(key=lambda item: item[0])
                chunk_starts = [value for value, _ in indexed]
                references = [item for _, item in indexed]
            except (AttributeError, TypeError, ValueError):
                chunk_starts = []
        client = await self._redis_manager.get_client()
        keys: list[str] = []
        bars: list[dict[str, Any]] = []
        # Keep each Redis response bounded. A full-range simulation may still
        # need every selected chunk, but one MGET containing dozens of 8 MiB
        # payloads monopolizes Redis output and can exceed the socket timeout.
        for offset in range(0, len(references), _MGET_BATCH_SIZE):
            reference_batch = references[offset : offset + _MGET_BATCH_SIZE]
            payloads = await read_immutable_payloads(
                client, [str(item["redisKey"]) for item in reference_batch], many=True
            )
            keys.extend(str(item["redisKey"]) for item in reference_batch)
            for reference, payload in zip(reference_batch, payloads, strict=True):
                if not isinstance(payload, bytes):
                    raise ValueError(
                        f"prepared market-data payload expired: {reference['redisKey']}"
                    )
                if hashlib.sha256(payload).hexdigest() != reference["checksum"]:
                    raise ValueError(
                        f"prepared market-data payload checksum mismatch: {dataset_key}"
                    )
                modeled_chunk_rows = []
                with pa.ipc.open_stream(payload) as reader:
                    _validate_historical_arrow(reader.schema, model_attestations.get(dataset_key))
                    if required_read_semantics_version is not None:
                        _validate_arrow_read_semantics(reader.schema, required_version=required_read_semantics_version)
                    if daily_owner is not None:
                        _validate_arrow_read_semantics(reader.schema, required_version="market-bars-read.v2")
                        fields=json.loads((reader.schema.metadata or {}).get(b"ati.requested_fields",b"null"))
                        if not isinstance(fields,list) or not set(DAILY_CLOCK_FIELDS).issubset(fields) or not set(DAILY_CLOCK_FIELDS).issubset(reader.schema.names):
                            raise MarketDataReferenceError("daily_clock_checksum_covered_projection_missing")
                    if include_regime_metadata:
                        _validate_regime_projection(reader.schema)
                    # Existing BT/SIM bounded windows use the same Arrow record slices;
                    # never materialize a whole Arrow table before filtering.
                    for record in reader:
                        for first in range(0, record.num_rows, _TIMESTAMP_BATCH_SIZE):
                            rows = record.slice(first, _TIMESTAMP_BATCH_SIZE).to_pylist()
                            if daily_owner is not None:
                                rows = validate_clock_rows(rows,daily_owner)
                            if dataset_key in model_attestations:
                                for row in rows:
                                    try:
                                        validate_historical_bar_row(row, timeframe=timeframe,
                                                                    historical_bar_model=historical_bar_model, resolved_evidence=resolved_evidence)
                                    except (ValueError, TypeError, KeyError) as exc:
                                        raise MarketDataReferenceError(f"invalid historical bar model row: {exc}") from exc
                                modeled_chunk_rows.extend(row["timestamp"] for row in rows)
                            bars.extend(rows)
                if dataset_key in model_attestations:
                    if (len(modeled_chunk_rows) != reference["rowCount"]
                            or any(left >= right for left, right in pairwise(modeled_chunk_rows))
                            or not modeled_chunk_rows
                            or _coverage_timestamp(reference["metadata"]["chunkStartTime"]) != modeled_chunk_rows[0]
                            or _coverage_timestamp(reference["metadata"]["chunkEndTime"]) != modeled_chunk_rows[-1]):
                        raise MarketDataReferenceError("historical bar model payload row count, order or bounds mismatch")
            next_offset = offset + len(reference_batch)
            if boundary is not None and chunk_starts and next_offset < len(references):
                evaluation_times = [
                    timestamp
                    for item in bars
                    if (timestamp := _parse_utc(item.get("timestamp"))) is not None
                    and boundary <= timestamp <= _utc(end)
                ]
                if evaluation_times and chunk_starts[next_offset] > min(evaluation_times):
                    break
        await _renew_payload_keys(client, keys, self._ttl_seconds)
        start_utc, end_utc = _utc(start), _utc(end)
        check_closure = (confirm_historical_closure and daily_owner is None and not model_attestations
                         and required_read_semantics_version == BAR_READ_SEMANTICS_VERSION
                         and manifest.get("referencePreparationComplete") is True)
        now = datetime.now(UTC) if check_closure else None
        observed_through = None
        normalized: list[dict[str, Any]] = []
        for bar in bars:
            timestamp = bar.get("timestamp")
            if isinstance(timestamp, str):
                timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if not isinstance(timestamp, datetime):
                continue
            timestamp = _utc(timestamp)
            # A later label in a checksum-verified payload is closure evidence
            # even when this replay page ends before it. Keep it out of the
            # returned rows and ignore labels beyond the current wall clock.
            if now is not None and timestamp <= now:
                observed_through = max(observed_through or timestamp, timestamp)
            if start_utc <= timestamp <= end_utc:
                bar["symbol"] = str(bar.get("symbol") or symbol).upper()
                # Backtest and simulation engines operate on datetime values.
                # Keep Arrow timestamps typed here; report serialization is the
                # boundary that converts them to ISO strings.
                bar["timestamp"] = timestamp
                bar["time"] = timestamp
                normalized.append(bar)
        normalized.sort(key=lambda item: item["timestamp"])
        if now is not None and normalized:
            from .bar_completion import archived_completion_cutoff, confirm_archived_bar
            archive_cutoff = archived_completion_cutoff(manifest, dataset_key, now=now)
            cutoff = max((stamp for stamp in (observed_through, archive_cutoff) if stamp is not None), default=None)
            for bar in normalized:
                confirm_archived_bar(bar, timeframe=timeframe, cutoff=cutoff)
        if include_regime_metadata:
            # Disabled indicators do not import/build calendars or rescan rows.
            # This uses the same checksum-verified cache, not another acquisition.
            from ati_shared_sdk.common.market_data.regime_source import attach_regime_source_metadata
            return attach_regime_source_metadata(normalized, manifest, symbol=symbol, timeframe=timeframe)
        return normalized


def _decode_locator(locator: str | None) -> dict[str, Any]:
    if not isinstance(locator, str) or not locator.startswith(_PREFIX):
        raise ValueError("invalid Studio market-data reference locator")
    try:
        payload = base64.urlsafe_b64decode(locator[len(_PREFIX) :].encode())
        decoded = json.loads(payload)
    except Exception as exc:
        raise ValueError("invalid Studio market-data reference locator") from exc
    if not isinstance(decoded, dict):
        raise ValueError("invalid Studio market-data reference locator")
    return decoded


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _reference_overlaps(
    reference: dict[str, Any],
    *,
    start: datetime,
    end: datetime,
) -> bool:
    """Select indexed chunks before loading their payloads.

    References produced before chunk bounds were added remain readable. An
    absent or malformed bound deliberately falls back to fetching that chunk;
    excluding an uncertain chunk could silently change a backtest result.
    """

    metadata = reference.get("metadata")
    if not isinstance(metadata, dict):
        return True
    try:
        chunk_start = _parse_utc(metadata.get("chunkStartTime"))
        chunk_end = _parse_utc(metadata.get("chunkEndTime"))
    except (TypeError, ValueError):
        return True
    if chunk_start is None or chunk_end is None:
        return True
    return chunk_end >= _utc(start) and chunk_start <= _utc(end)


def _parse_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _coverage_timestamp(value: Any) -> datetime:
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("timestamp reference requires timezone-aware bounds")
    return stamp.astimezone(UTC)


def _coverage_references(
    manifest: Mapping[str, Any], *, dataset_key: str, start: datetime, end: datetime,
    source_version: str, source_manifest: str,
) -> list[dict[str, Any]]:
    lower, upper = _coverage_timestamp(manifest.get("startTime")), _coverage_timestamp(manifest.get("endTime"))
    for field, is_start in (("datasetStartTimes", True), ("datasetEndTimes", False)):
        bounds = manifest.get(field)
        if bounds is not None:
            if not isinstance(bounds, Mapping):
                raise ValueError("invalid timestamp reference dataset bounds")
            if dataset_key in bounds:
                boundary = _coverage_timestamp(bounds[dataset_key])
                if is_start:
                    lower = max(lower, boundary)
                else:
                    upper = min(upper, boundary)
    # Timestamp batches are half-open; inclusive replay includes its final label.
    exclusive = bool((manifest.get("datasetEndExclusive") or {}).get(dataset_key, manifest.get("endExclusive", False)))
    if not exclusive:
        from datetime import timedelta
        upper += timedelta(microseconds=1)
    if not lower <= start < end <= upper:
        raise ValueError("requested timestamp window is outside the prepared source window")
    references = manifest.get("references")
    if not isinstance(references, list) or any(not isinstance(item, dict) for item in references):
        raise ValueError("timestamp references must be a list")
    selected = []
    for reference in references:
        reference_dataset = reference.get("datasetKey")
        if not isinstance(reference_dataset, str) or "|" not in reference_dataset:
            raise ValueError("timestamp reference dataset is not declared by its source")
        checksum = reference.get("checksum")
        if (not isinstance(checksum, str) or re.fullmatch(r"[0-9a-f]{64}", checksum) is None
                or reference.get("redisKey") != _PAYLOAD_KEY_PREFIX + checksum):
            raise ValueError("invalid content-addressed market-data payload key")
        count = reference.get("rowCount")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError("invalid timestamp reference row count")
        metadata = reference.get("metadata")
        if not isinstance(metadata, Mapping):
            raise ValueError("timestamp reference metadata is missing")
        chunk_start = metadata.get("chunkStartTime")
        chunk_end = metadata.get("chunkEndTime")
        if chunk_start is not None or chunk_end is not None:
            first, last = _coverage_timestamp(chunk_start), _coverage_timestamp(chunk_end)
            if first > last:
                raise ValueError("invalid timestamp reference chunk bounds")
            if last < start or first >= end:
                continue
        if reference_dataset == dataset_key:
            selected.append(reference)
    if all(item["metadata"].get("chunkStartTime") and item["metadata"].get("chunkEndTime") for item in selected):
        selected.sort(key=lambda item: _coverage_timestamp(item["metadata"]["chunkStartTime"]))
        for left, right in zip(selected, selected[1:]):
            if _coverage_timestamp(left["metadata"]["chunkEndTime"]) >= _coverage_timestamp(right["metadata"]["chunkStartTime"]):
                raise ValueError("prepared reference chunks overlap")
    return selected


def freeze_native_redis_bar_reads(locator, *, sources, end, bindings=None, final_labels=None):
    """Freeze this reader's selected immutable Redis payloads for the native worker."""
    from zoneinfo import ZoneInfo
    from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds

    manifest = _decode_locator(locator)
    _validate_manifest_read_semantics(manifest, required_version=BAR_READ_SEMANTICS_VERSION)
    if not all(manifest.get(key) is True for key in ("referencePreparationComplete", "sourceIdentityPinned", "endExclusive")):
        raise ValueError("native Redis reads require pinned end-exclusive source coverage")
    end = _coverage_timestamp(end)
    market_zone = ZoneInfo("America/New_York")

    def seconds(stamp):
        value = _coverage_timestamp(stamp)
        if value.microsecond:
            raise ValueError("native Redis read requires whole-second source bounds")
        return int(value.timestamp())

    result = []
    for symbol, timeframe in sources:
        key = f"{symbol}|{timeframe}"
        if (manifest.get("datasetEndExclusive") or {}).get(key, True) is not True:
            raise ValueError("native Redis reads require an end-exclusive dataset")
        start = max(_coverage_timestamp(manifest["startTime"]), _coverage_timestamp(manifest["datasetStartTimes"][key]))
        final_label = (final_labels or {}).get((symbol, timeframe), end)
        upper = min(_coverage_timestamp(final_label) + timedelta(microseconds=1), _coverage_timestamp(manifest["endTime"]),
                    _coverage_timestamp(manifest["datasetEndTimes"][key]))
        version, checksum = manifest["sourceDatasetVersions"][key], manifest["sourceManifestHashes"][key]
        binding = (bindings or {}).get(key, {})
        profile = (manifest.get("datasetProfiles") or {}).get(key, {})
        if not version or not checksum or binding.get("sourceVersionId") not in (None, version) or (
            binding.get("datasetId") not in (None, profile.get("datasetId"))
        ):
            raise ValueError("native Redis read binding differs from the prepared source")
        if sum(reference["rowCount"] for reference in manifest["references"] if reference["datasetKey"] == key) != manifest["datasetRowCounts"][key]:
            raise ValueError("native Redis read source row count mismatch")
        references = _coverage_references(manifest, dataset_key=key, start=start, end=upper,
                                          source_version=version, source_manifest=checksum)
        chunks = []
        for reference in references:
            metadata = reference["metadata"]
            if (metadata.get("sourceDatasetVersion"), metadata.get("sourceManifestHash")) != (version, checksum):
                raise ValueError("native Redis chunk source identity mismatch")
            chunks.append({"key": reference["redisKey"], "checksum": reference["checksum"], "rows": reference["rowCount"],
                           "first": seconds(metadata["chunkStartTime"]), "last": seconds(metadata["chunkEndTime"])})
        start_epoch = seconds(start)
        inclusive = upper - timedelta(microseconds=1) - datetime(1970, 1, 1, tzinfo=UTC)
        end_epoch = inclusive.days * 86_400 + inclusive.seconds
        offsets = []
        width = require_fixed_bar_timeframe_seconds(timeframe)
        for hour in range(start_epoch // 3600, (end_epoch + width) // 3600 + 1):
            shift = int(datetime.fromtimestamp(hour * 3600, market_zone).utcoffset().total_seconds())
            if not offsets or offsets[-1][1] != shift:
                offsets.append((hour * 3600, shift))
        result.append({"symbol": symbol, "timeframe": timeframe, "start": start_epoch, "end": end_epoch,
                       "newYorkOffsets": offsets, "chunks": chunks})
    return result



async def _renew_payload_keys(client: Any, keys: list[str], ttl_seconds: int) -> None:
    """Bound queued TTL commands, preserving the original total timeout.

    Only existing payload keys are renewed once. No retry: an unknown write
    result cannot extend retention a second time. Missing keys are not created.
    """
    await observe_redis_operation(_renew_payload_keys_once(client, keys, ttl_seconds),
                                  operation="PAYLOAD_TTL_PIPELINE")


async def _renew_payload_keys_once(client: Any, keys: list[str], ttl_seconds: int) -> None:
    async with asyncio.timeout(_REDIS_READ_TIMEOUT_SECONDS):
        for offset in range(0, len(keys), _TTL_COMMAND_BATCH_SIZE):
            pipe = client.pipeline(transaction=False)
            for key in keys[offset : offset + _TTL_COMMAND_BATCH_SIZE]:
                pipe.expire(key, ttl_seconds)
            await pipe.execute()

