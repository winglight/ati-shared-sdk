"""Strict same-clock row-aligned feature-set composition."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence


ROW_MERGE_VERSION = "row_merge.v1"


class RowMergeError(ValueError):
    def __init__(self, code: str, message: str, *, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True)
class RowMergeField:
    source: str
    target: str


@dataclass(frozen=True)
class RowMergeInput:
    alias: str
    fields: tuple[RowMergeField, ...]


@dataclass(frozen=True)
class RowMergePlan:
    primary_input_alias: str
    join_keys: tuple[str, ...]
    inputs: tuple[RowMergeInput, ...]

    @property
    def output_fields(self) -> tuple[str, ...]:
        return tuple(field.target for item in self.inputs for field in item.fields)

    @property
    def field_origins(self) -> dict[str, dict[str, str]]:
        return {
            field.target: {"inputAlias": item.alias, "sourceField": field.source}
            for item in self.inputs
            for field in item.fields
        }


def compile_row_merge_config(config: Mapping[str, Any]) -> RowMergePlan:
    allowed = {
        "version",
        "primaryInputAlias",
        "joinKeys",
        "inputs",
        "collisionPolicy",
        "missingRowPolicy",
    }
    unknown = sorted(set(config) - allowed)
    if unknown:
        raise RowMergeError("row_merge_config_invalid", f"Unknown fields: {', '.join(unknown)}.", path=unknown[0])
    if config.get("version") != ROW_MERGE_VERSION:
        raise RowMergeError("row_merge_version_invalid", f"version must be {ROW_MERGE_VERSION}.", path="version")
    if config.get("collisionPolicy", "error") != "error":
        raise RowMergeError("row_merge_policy_invalid", "collisionPolicy must be error.", path="collisionPolicy")
    if config.get("missingRowPolicy", "error") != "error":
        raise RowMergeError("row_merge_policy_invalid", "missingRowPolicy must be error.", path="missingRowPolicy")
    join_keys = config.get("joinKeys", ["symbol", "timestamp"])
    if not isinstance(join_keys, list) or not join_keys or any(not isinstance(item, str) or not item.strip() for item in join_keys):
        raise RowMergeError("row_merge_config_invalid", "joinKeys must be a non-empty string array.", path="joinKeys")
    normalized_keys = tuple(item.strip() for item in join_keys)
    if len(normalized_keys) != len(set(normalized_keys)):
        raise RowMergeError("row_merge_config_invalid", "joinKeys must be unique.", path="joinKeys")
    if normalized_keys != ("symbol", "timestamp"):
        raise RowMergeError(
            "row_merge_join_keys_invalid",
            "joinKeys must be exactly [symbol, timestamp].",
            path="joinKeys",
        )
    raw_inputs = config.get("inputs")
    if not isinstance(raw_inputs, list) or len(raw_inputs) < 2:
        raise RowMergeError("row_merge_inputs_invalid", "inputs must declare at least two aliases.", path="inputs")
    inputs: list[RowMergeInput] = []
    aliases: set[str] = set()
    targets: set[str] = set(normalized_keys)
    for index, raw in enumerate(raw_inputs):
        path = f"inputs[{index}]"
        if not isinstance(raw, Mapping):
            raise RowMergeError("row_merge_inputs_invalid", "Every input must be an object.", path=path)
        unknown_input = sorted(set(raw) - {"inputAlias", "select"})
        if unknown_input:
            raise RowMergeError("row_merge_config_invalid", f"Unknown input fields: {', '.join(unknown_input)}.", path=f"{path}.{unknown_input[0]}")
        alias = str(raw.get("inputAlias") or "").strip()
        if not alias or alias in aliases:
            raise RowMergeError("row_merge_input_alias_invalid", "inputAlias must be non-empty and unique.", path=f"{path}.inputAlias")
        aliases.add(alias)
        raw_fields = raw.get("select")
        if not isinstance(raw_fields, list) or not raw_fields:
            raise RowMergeError("row_merge_projection_invalid", "select must be a non-empty array.", path=f"{path}.select")
        fields: list[RowMergeField] = []
        source_names: set[str] = set()
        for field_index, raw_field in enumerate(raw_fields):
            field_path = f"{path}.select[{field_index}]"
            if not isinstance(raw_field, Mapping) or set(raw_field) - {"field", "as"}:
                raise RowMergeError("row_merge_projection_invalid", "Projection entries allow field and optional as only.", path=field_path)
            source = str(raw_field.get("field") or "").strip()
            target = str(raw_field.get("as") or source).strip()
            if not source or not target:
                raise RowMergeError("row_merge_projection_invalid", "Projection field names cannot be empty.", path=field_path)
            if source in source_names:
                raise RowMergeError("row_merge_projection_invalid", f"Field `{source}` is selected more than once for `{alias}`.", path=field_path)
            if target in targets:
                raise RowMergeError("row_merge_field_collision", f"Output field `{target}` collides with another projection or join key.", path=field_path)
            source_names.add(source)
            targets.add(target)
            fields.append(RowMergeField(source=source, target=target))
        inputs.append(RowMergeInput(alias=alias, fields=tuple(fields)))
    primary = str(config.get("primaryInputAlias") or "").strip()
    if primary not in aliases:
        raise RowMergeError("row_merge_primary_invalid", "primaryInputAlias must name a declared input.", path="primaryInputAlias")
    return RowMergePlan(primary_input_alias=primary, join_keys=normalized_keys, inputs=tuple(inputs))


def merge_row_aligned_features(
    frames: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    plan: RowMergePlan,
) -> list[dict[str, Any]]:
    declared_aliases = {item.alias for item in plan.inputs}
    if set(frames) != declared_aliases:
        missing = sorted(declared_aliases - set(frames))
        unexpected = sorted(set(frames) - declared_aliases)
        raise RowMergeError(
            "row_merge_inputs_incomplete",
            f"Connected aliases do not match config; missing={missing}, unexpected={unexpected}.",
        )
    normalized = {alias: [dict(row) for row in rows] for alias, rows in frames.items()}
    counts = {alias: len(rows) for alias, rows in normalized.items()}
    if not counts or any(count == 0 for count in counts.values()):
        raise RowMergeError("row_merge_rows_empty", "Every input must contain non-empty feature rows.")
    if len(set(counts.values())) != 1:
        raise RowMergeError("row_merge_row_count_mismatch", f"Input row counts differ: {counts}.")
    primary_rows = normalized[plan.primary_input_alias]
    projected_fields = frozenset(plan.output_fields)
    previous_key: tuple[Any, ...] | None = None
    seen_keys: set[tuple[Any, ...]] = set()
    result: list[dict[str, Any]] = []
    input_by_alias = {item.alias: item for item in plan.inputs}
    for index in range(len(primary_rows)):
        raw_keys_by_alias: dict[str, tuple[Any, ...]] = {}
        canonical_keys_by_alias: dict[str, tuple[Any, ...]] = {}
        for alias, rows in normalized.items():
            row = rows[index]
            missing_keys = [key for key in plan.join_keys if row.get(key) is None]
            if missing_keys:
                raise RowMergeError(
                    "row_merge_join_key_missing",
                    f"Input `{alias}` row {index} is missing join keys: {', '.join(missing_keys)}.",
                )
            raw_key = tuple(row[key] for key in plan.join_keys)
            raw_keys_by_alias[alias] = raw_key
            try:
                canonical_keys_by_alias[alias] = tuple(
                    _canonical_join_key_value(name, value)
                    for name, value in zip(plan.join_keys, raw_key, strict=True)
                )
            except (TypeError, ValueError) as exc:
                raise RowMergeError(
                    "row_merge_join_key_invalid",
                    f"Input `{alias}` row {index} has an invalid join key: {raw_key}.",
                ) from exc
        distinct = set(canonical_keys_by_alias.values())
        if len(distinct) != 1:
            raise RowMergeError(
                "row_merge_join_key_mismatch",
                f"Input keys differ at row {index}: {raw_keys_by_alias}.",
            )
        key = next(iter(distinct))
        if key in seen_keys:
            raise RowMergeError("row_merge_duplicate_key", f"Duplicate join key at row {index}: {key}.")
        if previous_key is not None and key <= previous_key:
            raise RowMergeError("row_merge_order_invalid", f"Join keys must be strictly increasing; row {index} has {key} after {previous_key}.")
        previous_key = key
        seen_keys.add(key)
        primary_key = raw_keys_by_alias[plan.primary_input_alias]
        merged = {
            name: value
            for name, value in zip(plan.join_keys, primary_key, strict=True)
        }
        # Projection must retain the primary causal clock. Otherwise a later
        # transform infers its period from the wake-up trigger (e.g. 1m) even
        # though these rows still belong to the primary 5m feature frame.
        for name in (
            "timeframe", "interval", "start", "end", "eventTime", "availableAt",
            "revisionAvailableAt", "is_closed", "isClosed", "decisionTime",
        ):
            if name in primary_rows[index] and name not in projected_fields:
                merged[name] = primary_rows[index][name]
        for alias in (item.alias for item in plan.inputs):
            row = normalized[alias][index]
            for field in input_by_alias[alias].fields:
                if field.source not in row:
                    raise RowMergeError(
                        "row_merge_projection_missing",
                        f"Input `{alias}` row {index} does not contain `{field.source}`.",
                    )
                merged[field.target] = row[field.source]
        result.append(merged)
    return result


def _canonical_join_key_value(name: str, value: Any) -> Any:
    if name == "symbol":
        normalized = str(value).strip().upper()
        if not normalized:
            raise ValueError("symbol join key cannot be empty")
        return normalized
    if name == "timestamp":
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str) and value.strip():
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        else:
            raise ValueError("timestamp join key must be a datetime or ISO string")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return value


__all__ = [
    "ROW_MERGE_VERSION",
    "RowMergeError",
    "RowMergeField",
    "RowMergeInput",
    "RowMergePlan",
    "compile_row_merge_config",
    "merge_row_aligned_features",
]
