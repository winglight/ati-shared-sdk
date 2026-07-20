"""Canonical FeatureFrame normalization for declarative strategy runtimes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any


REQUIRED_FEATURE_FRAME_FIELDS = frozenset(
    {"symbol", "timestamp", "timeframe", "open", "high", "low", "close", "volume"}
)


class FeatureFrameError(ValueError):
    def __init__(self, message: str, *, code: str, path: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


def parse_utc_timestamp(value: Any, *, path: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise FeatureFrameError(
                f"Invalid ISO timestamp: {value}", code="feature_frame_invalid_timestamp", path=path
            ) from exc
    else:
        raise FeatureFrameError("Timestamp is required.", code="feature_frame_invalid_timestamp", path=path)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FeatureFrameError(
            "FeatureFrame timestamps must carry an explicit UTC offset.",
            code="feature_frame_timestamp_not_utc",
            path=path,
        )
    parsed = parsed.astimezone(UTC)
    return parsed


def utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def normalize_feature_frame(
    rows: Sequence[Mapping[str, Any]],
    *,
    partition_by: Sequence[str] = ("symbol",),
    order_by: str = "timestamp",
    stable_sequence: str | None = None,
    require_closed: bool = True,
) -> list[dict[str, Any]]:
    """Validate and stably normalize FeatureFrame rows without hiding bad input order."""
    normalized: list[dict[str, Any]] = []
    previous_by_partition: dict[tuple[Any, ...], tuple[datetime, Any]] = {}
    for index, item in enumerate(rows):
        if not isinstance(item, Mapping):
            raise FeatureFrameError(
                "FeatureFrame row must be an object.", code="feature_frame_invalid_row", path=f"rows[{index}]"
            )
        row = dict(item)
        missing = sorted(REQUIRED_FEATURE_FRAME_FIELDS - row.keys())
        if missing:
            raise FeatureFrameError(
                f"FeatureFrame row is missing fields: {', '.join(missing)}",
                code="feature_frame_missing_field",
                path=f"rows[{index}]",
            )
        if require_closed and row.get("is_closed", row.get("isClosed", True)) is False:
            raise FeatureFrameError(
                "Open bars cannot enter a causal FeatureFrame.",
                code="feature_frame_bar_not_closed",
                path=f"rows[{index}].is_closed",
            )
        timestamp = parse_utc_timestamp(row.get(order_by), path=f"rows[{index}].{order_by}")
        row[order_by] = utc_iso(timestamp)
        if row.get("end") is not None:
            row["end"] = utc_iso(parse_utc_timestamp(row["end"], path=f"rows[{index}].end"))
        partition = tuple(row.get(key) for key in partition_by)
        if any(value is None for value in partition):
            raise FeatureFrameError(
                "Partition fields must be present.",
                code="feature_frame_missing_partition",
                path=f"rows[{index}]",
            )
        sequence = row.get(stable_sequence) if stable_sequence else index
        previous = previous_by_partition.get(partition)
        if previous is not None:
            previous_time, previous_sequence = previous
            if timestamp < previous_time:
                raise FeatureFrameError(
                    "FeatureFrame rows are out of order within a partition.",
                    code="feature_frame_out_of_order",
                    path=f"rows[{index}].{order_by}",
                )
            if timestamp == previous_time and (not stable_sequence or sequence == previous_sequence):
                raise FeatureFrameError(
                    "FeatureFrame contains a duplicate timestamp without a unique stable sequence.",
                    code="feature_frame_duplicate_timestamp",
                    path=f"rows[{index}].{order_by}",
                )
        previous_by_partition[partition] = (timestamp, sequence)
        normalized.append(row)
    return sorted(
        normalized,
        key=lambda row: (
            *(str(row.get(key)) for key in partition_by),
            parse_utc_timestamp(row[order_by], path=order_by),
            row.get(stable_sequence, 0) if stable_sequence else 0,
        ),
    )


def partition_feature_frame(
    rows: Sequence[Mapping[str, Any]], partition_by: Sequence[str] = ("symbol",)
) -> dict[tuple[Any, ...], list[dict[str, Any]]]:
    partitions: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        partitions[tuple(row.get(key) for key in partition_by)].append(dict(row))
    return dict(partitions)
