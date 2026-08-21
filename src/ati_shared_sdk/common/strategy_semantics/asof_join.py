"""Strictly causal backward ASOF join for multi-timeframe feature rows."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
import re
from typing import Any

from .feature_frame import FeatureFrameError, parse_utc_timestamp


ASOF_JOIN_VERSION = "feature_asof_join.v1"

# Keep the causal row identity and ordinary OHLCV inputs available to downstream
# feature nodes even when outputFeatures projects custom feature columns.
_ROW_CONTRACT_FIELDS = frozenset(
    {
        "symbol",
        "timeframe",
        "interval",
        "timestamp",
        "time",
        "start",
        "end",
        "eventTime",
        "availableAt",
        "is_closed",
        "isClosed",
        "open",
        "high",
        "low",
        "close",
        "volume",
    }
)


def causal_asof_join(
    primary_rows: Sequence[Mapping[str, Any]],
    context_frames: Sequence[Sequence[Mapping[str, Any]]],
    *,
    config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    if config.get("version") != ASOF_JOIN_VERSION:
        raise FeatureFrameError("Unsupported ASOF version.", code="asof_version_unsupported", path="config.version")
    if config.get("direction", "backward") != "backward":
        raise FeatureFrameError("Only backward ASOF is causal.", code="asof_direction_invalid", path="config.direction")
    if config.get("requireClosed", True) is not True:
        raise FeatureFrameError("ASOF context must require closed bars.", code="asof_closed_required", path="config.requireClosed")
    left_time = str(config.get("leftTime") or "end")
    right_time = str(config.get("rightTime") or "end")
    partition_by = tuple(config.get("partitionBy") or ["symbol"])
    allow_exact = bool(config.get("allowExactMatches", True))
    prefix = bool(config.get("prefixByTimeframe", True))
    prefix_separator = str(config.get("prefixSeparator") or ".")
    if prefix_separator not in {".", "_", "__"}:
        raise FeatureFrameError(
            "ASOF prefixSeparator must be one of '.', '_', or '__'.",
            code="asof_prefix_separator_invalid",
            path="config.prefixSeparator",
        )
    prefix_leading = str(config.get("prefixLeading") or "")
    if prefix_leading and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prefix_leading) is None:
        raise FeatureFrameError(
            "ASOF prefixLeading must be an identifier prefix.",
            code="asof_prefix_leading_invalid",
            path="config.prefixLeading",
        )
    raw_output_features = config.get("outputFeatures")
    output_features = (
        frozenset(
            item.strip()
            for item in raw_output_features
            if isinstance(item, str) and item.strip()
        )
        if isinstance(raw_output_features, Sequence)
        and not isinstance(raw_output_features, (str, bytes))
        and raw_output_features
        else None
    )
    indexes: list[dict[tuple[Any, ...], tuple[list[Any], list[dict[str, Any]]]]] = []
    for frame_index, frame in enumerate(context_frames):
        grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
        for row_index, raw in enumerate(frame):
            row = dict(raw)
            if row.get("is_closed", row.get("isClosed", True)) is False:
                raise FeatureFrameError("Context bar is not closed.", code="asof_context_not_closed", path=f"context[{frame_index}][{row_index}]")
            grouped[tuple(row.get(key) for key in partition_by)].append(row)
        index: dict[tuple[Any, ...], tuple[list[Any], list[dict[str, Any]]]] = {}
        for key, rows in grouped.items():
            ordered = sorted(rows, key=lambda row: parse_utc_timestamp(row.get(right_time), path=right_time))
            times = [parse_utc_timestamp(row.get(right_time), path=right_time) for row in ordered]
            if len(times) != len(set(times)):
                raise FeatureFrameError("Duplicate ASOF context timestamp.", code="asof_duplicate_timestamp", path=f"context[{frame_index}]")
            index[key] = (times, ordered)
        indexes.append(index)
    output: list[dict[str, Any]] = []
    for left_index, raw_left in enumerate(primary_rows):
        left = dict(raw_left)
        key = tuple(left.get(item) for item in partition_by)
        left_at = parse_utc_timestamp(left.get(left_time), path=f"primary[{left_index}].{left_time}")
        merged = (
            {
                field: value
                for field, value in left.items()
                if field in _ROW_CONTRACT_FIELDS or field in output_features
            }
            if output_features is not None
            else dict(left)
        )
        for frame_index, index in enumerate(indexes):
            times, rows = index.get(key, ([], []))
            position = bisect_right(times, left_at) - 1 if allow_exact else __import__("bisect").bisect_left(times, left_at) - 1
            match = rows[position] if position >= 0 else None
            exemplar = match or (rows[0] if rows else {})
            timeframe = str(exemplar.get("timeframe") or exemplar.get("interval") or frame_index)
            prefix_value = f"{prefix_leading}{timeframe}{prefix_separator}" if prefix else ""
            if match is None:
                if output_features is None:
                    for field in node_fields(rows, partition_by, right_time):
                        merged[f"{prefix_value}{field}"] = None
                continue
            for field, value in match.items():
                if field not in {*partition_by, right_time, "timestamp", "end", "is_closed", "isClosed"}:
                    output_field = f"{prefix_value}{field}"
                    if output_features is None or output_field in output_features:
                        merged[output_field] = value
        if output_features is not None:
            for field in output_features:
                merged.setdefault(field, None)
        output.append(merged)
    return output


def node_fields(rows: Sequence[Mapping[str, Any]], partition_by: Sequence[str], right_time: str) -> set[str]:
    excluded = {*partition_by, right_time, "timestamp", "end", "is_closed", "isClosed"}
    return {field for row in rows for field in row if field not in excluded}
