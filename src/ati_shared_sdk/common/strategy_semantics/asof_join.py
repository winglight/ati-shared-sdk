"""Strictly causal backward ASOF join for multi-timeframe feature rows."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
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
        "computationEvidence",
        "decisionTime",
    }
)


class _AvailabilityIndex:
    """Rightmost end-qualified observation available by the decision clock.

    A minimum-availability segment tree avoids scanning an entire historical
    prefix for every primary row when many revisions arrive late.
    """
    def __init__(self, rows, right_time):
        self.size = 1
        while self.size < len(rows):
            self.size *= 2
        infinity = datetime.max.replace(tzinfo=timezone.utc)
        self.minimum = [infinity] * (2 * self.size)
        for index, row in enumerate(rows):
            end = parse_utc_timestamp(row.get(right_time), path=right_time)
            if "availableAt" in row:
                available = parse_utc_timestamp(row["availableAt"], path="availableAt") if row["availableAt"] is not None else infinity
            else:
                available = end  # Compatibility for legacy end-clock frames.
            if row.get("revisionAvailableAt") is not None:
                available = max(available, parse_utc_timestamp(row["revisionAvailableAt"], path="revisionAvailableAt"))
            self.minimum[self.size + index] = max(end, available)
        for index in range(self.size - 1, 0, -1):
            self.minimum[index] = min(self.minimum[index * 2], self.minimum[index * 2 + 1])

    def rightmost(self, maximum_position, decision_time):
        def visit(node, low, high):
            if low > maximum_position or self.minimum[node] > decision_time:
                return -1
            if low == high:
                return low
            middle = (low + high) // 2
            found = visit(node * 2 + 1, middle + 1, high)
            return found if found >= 0 else visit(node * 2, low, middle)
        return visit(1, 0, self.size - 1) if maximum_position >= 0 else -1


def causal_asof_join(
    primary_rows: Sequence[Mapping[str, Any]],
    context_frames: Sequence[Sequence[Mapping[str, Any]]],
    *,
    config: Mapping[str, Any],
    required_primary_fields: frozenset[str] = frozenset(),
    context_field_schemas: Sequence[Mapping[str, Any] | None] | None = None,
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
    if context_field_schemas is not None and len(context_field_schemas) != len(context_frames):
        raise FeatureFrameError('ASOF context schema count mismatch.', code='asof_context_schema_invalid', path='context')
    for schema in context_field_schemas or ():
        if schema is not None and (not isinstance(schema, Mapping)
                or set(schema) != {'timeframe', 'fields'}
                or not isinstance(schema['timeframe'], str) or not schema['timeframe']
                or not isinstance(schema['fields'], (list, tuple))
                or any(not isinstance(name, str) or not name for name in schema['fields'])):
            raise FeatureFrameError('Invalid declared ASOF context schema.', code='asof_context_schema_invalid', path='context')
    indexes: list[dict[tuple[Any, ...], tuple[list[Any], list[dict[str, Any]], _AvailabilityIndex]]] = []
    for frame_index, frame in enumerate(context_frames):
        grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
        for row_index, raw in enumerate(frame):
            row = dict(raw)
            if row.get("is_closed", row.get("isClosed", True)) is False:
                raise FeatureFrameError("Context bar is not closed.", code="asof_context_not_closed", path=f"context[{frame_index}][{row_index}]")
            grouped[tuple(row.get(key) for key in partition_by)].append(row)
        index: dict[tuple[Any, ...], tuple[list[Any], list[dict[str, Any]], _AvailabilityIndex]] = {}
        for key, rows in grouped.items():
            ordered = sorted(rows, key=lambda row: parse_utc_timestamp(row.get(right_time), path=right_time))
            times = [parse_utc_timestamp(row.get(right_time), path=right_time) for row in ordered]
            if len(times) != len(set(times)):
                raise FeatureFrameError("Duplicate ASOF context timestamp.", code="asof_duplicate_timestamp", path=f"context[{frame_index}]")
            index[key] = (times, ordered, _AvailabilityIndex(ordered, right_time))
        indexes.append(index)
    output: list[dict[str, Any]] = []
    for left_index, raw_left in enumerate(primary_rows):
        left = dict(raw_left)
        key = tuple(left.get(item) for item in partition_by)
        left_at = parse_utc_timestamp(left.get(left_time), path=f"primary[{left_index}].{left_time}")
        decision_at = parse_utc_timestamp(left.get("decisionTime"), path=f"primary[{left_index}].decisionTime") if left.get("decisionTime") is not None else left_at
        merged = (
            {
                field: value
                for field, value in left.items()
                if field in _ROW_CONTRACT_FIELDS or field in output_features or field in required_primary_fields
            }
            if output_features is not None
            else dict(left)
        )
        if isinstance(merged.get("computationEvidence"), Mapping):
            merged["computationEvidence"] = dict(merged["computationEvidence"])
        for frame_index, index in enumerate(indexes):
            times, rows, availability = index.get(key, ([], [], None))
            position = bisect_right(times, left_at) - 1 if allow_exact else __import__("bisect").bisect_left(times, left_at) - 1
            if availability is not None:
                position = availability.rightmost(position, decision_at)
            match = rows[position] if position >= 0 else None
            exemplar = match or (rows[0] if rows else {})
            declared = context_field_schemas[frame_index] if context_field_schemas is not None else None
            timeframe = str((declared or {}).get('timeframe') or exemplar.get("timeframe") or exemplar.get("interval") or frame_index)
            prefix_value = f"{prefix_leading}{timeframe}{prefix_separator}" if prefix else ""
            if isinstance(exemplar.get("computationEvidence"), Mapping) and (match is not None or declared is None):
                quality = merged.setdefault("computationEvidence", {})
                for alias, evidence in exemplar["computationEvidence"].items():
                    output_alias = prefix_value + alias
                    if output_features is None or output_alias in output_features:
                        quality[output_alias] = dict(evidence) if match is not None else {"value": None, "status": "warmup", "reason": "insufficient_history", "reasons": ["insufficient_history"], "availableAt": None}
            if match is None:
                if output_features is None:
                    fields = (set(declared['fields']) - {*partition_by, right_time, 'timestamp', 'end', 'is_closed', 'isClosed'}
                              if declared is not None else node_fields(rows, partition_by, right_time))
                    for field in fields:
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

