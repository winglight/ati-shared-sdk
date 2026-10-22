"""Canonical raw-source identity for new research freezes and cache keys."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


SOURCE_IDENTITY_FIELDS = ("sourceDatasetVersions", "sourceManifestHashes")


def canonical_source_identity(
    value: Any, datasets: Sequence[tuple[str, str]],
) -> dict[str, dict[str, str]]:
    """Require every frozen dataset; never infer an absent legacy identity."""
    expected = {f"{symbol.strip().upper()}|{timeframe.removeprefix('bar_').strip().lower()}"
                for symbol, timeframe in datasets}
    if not expected or not isinstance(value, Mapping) or set(value) != set(SOURCE_IDENTITY_FIELDS):
        raise ValueError("complete frozen research source identity is required")
    result = {}
    for field in SOURCE_IDENTITY_FIELDS:
        identities = value[field]
        if (not isinstance(identities, Mapping) or set(identities) != expected
                or any(not isinstance(item, str) or not item.strip() or len(item) > 256 for item in identities.values())):
            raise ValueError(f"frozen research source identity does not match datasets: {field}")
        result[field] = {key: identities[key] for key in sorted(expected)}
    return result


def source_identity_from_coverage(
    rows: Sequence[Mapping[str, Any]], datasets: Sequence[tuple[str, str]],
) -> dict[str, dict[str, str]]:
    keys = [row.get("datasetKey") for row in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate research source coverage identity")
    return canonical_source_identity({
        "sourceDatasetVersions": {row["datasetKey"]: row.get("datasetVersion") for row in rows},
        "sourceManifestHashes": {row["datasetKey"]: row.get("manifestHash") for row in rows},
    }, datasets)
