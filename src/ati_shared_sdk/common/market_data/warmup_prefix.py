"""Explicit, read-only prefixes for ordinary raw Alpaca SIP backtests.

A prefix is not another scoring source or a registered source union. Its exact
bounded rows are validated by the existing query/reference owner and retained
separately. Only the frozen first evaluation page can consume them as history.
"""
from collections.abc import Mapping
from datetime import timedelta
import math

from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
from ati_shared_sdk.common.market_data.references import decode_reference_locator, encode_reference_locator, reference_content_fingerprint, validate_reference_read_semantics
from ati_shared_sdk.common.market_data.registered_read_tail import instant, ordinary_bound_read

VERSION = "warmup-source-prefix.v1"
FIELD = "warmupSourcePrefixes"
BINDING_FIELDS = {"sourceVersionId", "datasetId", "startTime", "endTime"}
IDENTITY_FIELDS = ("provider", "feed", "connectionId", "rawOnly", "priceAdjustment",
                   "timestampConvention", "timezone", "calendar")


def fail(reason):
    raise ValueError(f"market_data_warmup_prefix_invalid: {reason}")


def request_prefixes(request, *, manifest=None):
    values = getattr(request, "market_data_warmup_source_bindings", None) or {}
    if not isinstance(values, Mapping):
        fail("bindings must be an object")
    if values and (getattr(request, "mode", None) != "backtest"
            or getattr(getattr(request, "data_source", None), "type", None) != "market_data_service"
            or getattr(request, "market_data_adjustment_view", None) != "raw"
            or not ordinary_bound_read(request)
            or getattr(request, "historical_bar_model", None)):
        fail("only ordinary source-bound raw backtests support explicit prefixes")
    primary = getattr(request, "market_data_source_bindings", None) or {}
    if not values and not primary:
        locator = getattr(request, "market_data_snapshot_locator", None)
        if locator:
            try:
                frozen = decode_reference_locator(locator) if manifest is None else manifest
            except ValueError:
                # Legacy/injected readers retain ownership of invalid-locator
                # errors. This branch never consumes any prefix or raw data.
                return {}
            if frozen.get(FIELD):
                fail("prepared prefix requires its explicit scoring and warmup bindings")
        return {}
    result = {}
    for key, value in values.items():
        if (not isinstance(key, str) or key.count("|") != 1 or not isinstance(primary.get(key, {}), Mapping)
                or not isinstance(value, Mapping) or set(value) - BINDING_FIELDS
                or not {"startTime", "endTime"}.issubset(value)
                or any(not isinstance(v, str) or not v.strip() for v in value.values())):
            fail("expected optional source annotations and an explicit half-open interval for a scoring dataset")
        symbol, timeframe = key.split("|")
        if symbol != symbol.strip().upper() or timeframe not in {"1m", "5m", "15m", "30m"}:
            fail("unsupported dataset clock")
        lower, upper = instant(value["startTime"]), instant(value["endTime"])
        if not lower < upper <= instant(request.start_time):
            fail("prefix must end before the unchanged scoring window")
        result[key] = {**value, "startTime": lower.isoformat(), "endTime": upper.isoformat()}
    locator = getattr(request, "market_data_snapshot_locator", None)
    if locator:
        manifest = decode_reference_locator(locator) if manifest is None else manifest
        frozen = manifest.get(FIELD) or {}
        if not isinstance(frozen, Mapping) or set(frozen) != set(result):
            fail("request and prepared prefix set differ")
        for key, binding in result.items():
            item = frozen[key]
            if (not isinstance(item, Mapping) or item.get("binding") != binding
                    or item.get("mainBinding") != primary.get(key, {})
                    or not instant(item["scoreStartTime"]) <= instant(request.start_time)
                    <= instant(request.end_time) <= instant(item["scoreEndTime"])):
                fail("prepared prefix or scoring source/window differs")
            validate_plan(key, item, manifest)
    return result


def validate_plan(key, item, main_manifest=None):
    if item.get("schemaVersion") != VERSION:
        fail("unknown prepared prefix version")
    binding, manifest = item["binding"], item["manifest"]
    if not isinstance(manifest, Mapping) or FIELD in manifest:
        fail("invalid nested prefix manifest")
    if (item.get("contentFingerprint") != reference_content_fingerprint(encode_reference_locator(manifest))
            or manifest.get("adjustmentView") != "raw"
            or manifest.get("sourceIdentityPinned") is not True
            or manifest.get("referencePreparationComplete") is not True
            or manifest.get("endExclusive") is not True):
        fail("prefix reference identity or completion differs")
    profile = (manifest.get("datasetProfiles") or {}).get(key) or {}
    if (profile.get("timestampConvention") not in {None, "bar_start"}
            or profile.get("priceAdjustment") not in {None, "none", "raw"}):
        fail("prefix physical clock or price semantics differ from raw bar-start history")
    if (set(manifest.get("sourceDatasetVersions") or {}) != {key}
            or set(manifest.get("sourceManifestHashes") or {}) != {key}
            or any(row.get("datasetKey") != key for row in manifest.get("references", []))):
        fail("prefix source identity differs")
    validate_reference_read_semantics(encode_reference_locator(manifest), required_version=BAR_READ_SEMANTICS_VERSION)
    lower, upper = instant(binding["startTime"]), instant(binding["endTime"])
    if (instant(manifest["startTime"]) != lower or instant(manifest["endTime"]) != upper
            or not lower < upper <= instant(item["scoreStartTime"])):
        fail("prefix range or producer differs")
    count = item.get("requiredBars")
    step = timedelta(minutes=int(key.split("|")[1][:-1]))
    if (isinstance(count, bool) or not isinstance(count, int) or not 0 < count <= 8192
            or upper - lower != step * count or lower.timestamp() % step.total_seconds()):
        fail("prefix must be exactly the compiled bar-history interval")
    if main_manifest is not None:
        prefix_checksums = {row["checksum"] for row in manifest["references"]}
        for reference in main_manifest.get("references", []):
            if reference.get("datasetKey") != key:
                continue
            metadata = reference.get("metadata") or {}
            if (reference.get("checksum") in prefix_checksums
                    or metadata.get("sourceIdentityPinned") is not True
                    or metadata.get("sourceDatasetVersion") != (main_manifest.get("sourceDatasetVersions") or {}).get(key)
                    or metadata.get("sourceManifestHash") != (main_manifest.get("sourceManifestHashes") or {}).get(key)):
                fail("prefix or foreign references cannot enter the scoring source")
        main_profile = (main_manifest.get("datasetProfiles") or {}).get(key) or {}
        if (main_manifest.get("adjustmentView") != "raw"
                or main_profile.get("timestampConvention") not in {None, "bar_start"}
                or main_profile.get("priceAdjustment") not in {None, "none", "raw"}):
            fail("main physical clock or price semantics differ from raw bar-start history")
        first = instant(item["firstEvaluationTime"])
        if (not instant(item["scoreStartTime"]) <= first < instant(item["scoreEndTime"])
                or upper > instant(main_manifest["datasetStartTimes"][key])):
            fail("prefix overlaps or changes the main scoring source")


async def prepare_prefixes(client, reader, request, datasets, requirements, main_sources):
    bindings = request_prefixes(request)
    result = {}
    for key, binding in bindings.items():
        dataset = tuple(key.split("|"))
        requirement = requirements.get(dataset)
        if (dataset not in datasets or requirement is None or requirement.calendar_windows
                or not 0 < requirement.bar_warmup <= 8192):
            fail("prefix requires a used dataset with an exact compiled bar-only history requirement")
        primary = (getattr(request, "market_data_source_bindings", None) or {}).get(key, {})
        # Read the explicitly requested prefix, not a catalog approximation of
        # its availability. Actual source metadata is retained in the manifest.
        lower, upper = instant(binding["startTime"]), instant(binding["endTime"])
        step = timedelta(minutes=int(dataset[1][:-1]))
        if upper - lower != step * requirement.bar_warmup or lower.timestamp() % step.total_seconds():
            fail("prefix interval must contain exactly the compiled bar history, not the optional lookback floor")
        manifest = await client.prepare_references([dataset], start=lower, end=upper, adjustment_view="raw",
            require_complete_coverage=False, required_coverage_start=lower, required_coverage_end=upper,
            source_bindings={key: {k: binding[k] for k in ("sourceVersionId", "datasetId") if k in binding}},
            pin_source_identity=True, end_exclusive=True)
        item = {"schemaVersion": VERSION, "binding": binding, "mainBinding": dict(primary),
            "scoreStartTime": instant(request.start_time).isoformat(), "scoreEndTime": instant(request.end_time).isoformat(),
            "requiredBars": requirement.bar_warmup,
            "sourceIdentity": {k: (manifest.get("datasetProfiles") or {}).get(key, {}).get(k)
                               for k in IDENTITY_FIELDS}, "manifest": manifest,
            "contentFingerprint": reference_content_fingerprint(encode_reference_locator(manifest))}
        await read_prefix(reader, key, item)
        result[key] = item
    return result


async def read_prefix(reader, key, item):
    validate_plan(key, item)
    binding, manifest = item["binding"], item["manifest"]
    lower, upper = instant(binding["startTime"]), instant(binding["endTime"])
    symbol, timeframe = key.split("|")
    rows = []
    iterator = reader.iter_bar_batches(encode_reference_locator(manifest), symbol=symbol, timeframe=timeframe,
        start=lower, end=upper, source_version=manifest["sourceDatasetVersions"][key],
        source_manifest=manifest["sourceManifestHashes"][key])
    try:
        async for batch in iterator:
            rows.extend(batch)
            if len(rows) > item["requiredBars"]:
                fail("too many prefix bars")
    finally:
        await iterator.aclose()
    step = timedelta(minutes=int(timeframe[:-1]))
    if len(rows) != item["requiredBars"]:
        fail("prefix has missing bars")
    for index, row in enumerate(rows):
        stamp = instant(row.get("timestamp") or row.get("time"))
        if (stamp != lower + index * step or row.get("symbol") != symbol or row.get("timeframe") != timeframe
                or any(row.get(field) is not None and row[field] is not True
                       for field in ("is_closed", "isClosed", "closed"))):
            fail("prefix bars are missing, duplicated, unordered, off-grid, foreign or unclosed")
        for field in ("open", "high", "low", "close", "volume"):
            value = row.get(field)
            if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                    or (value < 0 if field == "volume" else value <= 0)):
                fail("prefix requires complete finite raw OHLCV bars")
        if row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"]):
            fail("prefix OHLC bounds are inconsistent")
        closed = stamp + step
        # Only actual bar-start semantics permit deriving a missing close.
        # Unknown metadata must instead supply real close and availability.
        profile = (manifest.get("datasetProfiles") or {}).get(key) or {}
        if (profile.get("timestampConvention") != "bar_start"
                and (row.get("end") is None or not any(row.get(field) is not None
                     for field in ("availableAt", "available_at")))):
            fail("prefix needs actual close and availability when source clock is unknown")
        if row.get("end") is not None and instant(row["end"]) != closed:
            fail("prefix explicit close differs from the registered clock")
        if closed > upper or any(instant(row[field]) < closed or instant(row[field]) > upper
                for field in ("availableAt", "available_at") if row.get(field) is not None):
            fail("prefix was not closed and available by its declared end")
    return rows


async def prepend_first_page(reader, manifest, key, bars):
    item = (manifest.get(FIELD) or {}).get(key)
    if item is None or not bars:
        return bars
    validate_plan(key, item, manifest)
    first = instant(item["firstEvaluationTime"])
    # Include the context whenever a bounded replay page still contains the
    # first evaluation row, including the first page after a holiday/weekend.
    # Later pages have their own main-source history and never reread the prefix.
    stamps = [instant(row.get("timestamp") or row.get("time")) for row in bars]
    if any(b <= a for a, b in zip(stamps, stamps[1:])):
        fail("main page is not strictly ordered")
    if first not in stamps:
        return bars
    prefix = await read_prefix(reader, key, item)
    if instant(prefix[-1]["timestamp"]) >= stamps[0]:
        fail("prefix overlaps the main page")
    return [*prefix, *bars]

