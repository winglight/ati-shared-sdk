"""Passive query-owner measurements, excluded from data identities and Arrow.

Cache outcomes describe the existing owner page cache, never operating-system
disk cache or native-job readiness. Unknown counters stay unknown.
"""
from __future__ import annotations

import math
from collections.abc import Mapping

PAGE_OBSERVATION_VERSION = "market-data-page-observation.v1"


def _count(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**63-1


def _seconds(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def owner_page_observation(chunk, elapsed):
    """Called only by the actual QueryService after its page operation."""
    if not chunk.get("datasetKey"):
        outcome = "NO_SOURCE_READ"
    else:
        outcome = "HIT" if chunk.get("cacheHit") is True else "MISS"
    metadata = chunk.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    if outcome in {"HIT", "NO_SOURCE_READ"}:
        scanned = decoded = 0
    elif metadata.get("sourceIdentityPinned") is True:
        scanned, decoded = metadata.get("scannedRows"), metadata.get("decodedRows")
        scanned = scanned if _count(scanned) else None
        decoded = decoded if _count(decoded) else None
    else:
        scanned = decoded = None
    return {"schemaVersion":PAGE_OBSERVATION_VERSION,"cacheOutcome":outcome,
        "ownerSeconds":elapsed if _seconds(elapsed) else None,
        "scannedRows":scanned,"decodedRows":decoded}


def accumulate_page_observation(previous, observation):
    """Return fresh scalar-only state; never retain a caller payload or path."""
    result = dict(previous) if previous else {
        "schemaVersion":"market-data-preparation-observations.v1",
        "pages":0,"cacheHits":0,"cacheMisses":0,"terminalPages":0,"unknownPages":0,
        "ownerSeconds":0.0,"scannedRows":0,"decodedRows":0}
    result["pages"] += 1
    valid = (isinstance(observation, Mapping)
        and observation.get("schemaVersion") == PAGE_OBSERVATION_VERSION
        and isinstance(observation.get("cacheOutcome"), str)
        and observation.get("cacheOutcome") in {"HIT","MISS","NO_SOURCE_READ"})
    if not valid:
        result["unknownPages"] += 1
        result.update(ownerSeconds=None,scannedRows=None,decodedRows=None)
        return result
    key = {"HIT":"cacheHits","MISS":"cacheMisses","NO_SOURCE_READ":"terminalPages"}[observation["cacheOutcome"]]
    result[key] += 1
    for field, validator in (("ownerSeconds",_seconds),("scannedRows",_count),("decodedRows",_count)):
        value = observation.get(field)
        if result[field] is None or not validator(value):
            result[field] = None
        else:
            total = result[field] + value
            result[field] = total if validator(total) else None
    return result


def preparation_cache_outcome(observations):
    if (not isinstance(observations, Mapping)
        or observations.get("schemaVersion") != "market-data-preparation-observations.v1"
        or observations.get("unknownPages") != 0):
        return "UNKNOWN"
    hits, misses = observations.get("cacheHits",0), observations.get("cacheMisses",0)
    if hits and misses:
        return "MIXED"
    if hits:
        return "ALL_PAGES_HIT"
    if misses:
        return "ALL_PAGES_MISS"
    return "NO_SOURCE_READ"

