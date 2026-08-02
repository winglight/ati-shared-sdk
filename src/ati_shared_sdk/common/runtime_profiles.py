"""Versioned U1E Fee/Cost/Fill/Execution profile snapshots and references."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .effective_runtime_plan import ProfileKind, RuntimeModelProfileRefV1
from .execution_templates import FeeProfile
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)


def _profile_safe_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _profile_safe_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_profile_safe_value(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return canonical_utc_timestamp(value)
    if isinstance(value, Decimal):
        return canonical_decimal_string(value)
    if isinstance(value, float):
        return canonical_decimal_string(Decimal(str(value)))
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise UnifiedRuntimeContractError(f"unsupported runtime profile value: {type(value).__name__}")


def compute_runtime_model_profile_hash(
    *,
    kind: ProfileKind,
    profile_id: str,
    version: str,
    config: Mapping[str, Any],
) -> str:
    return compute_runtime_contract_hash(
        {
            "kind": kind,
            "profileId": profile_id,
            "version": version,
            "config": _profile_safe_value(config),
        }
    )


class RuntimeModelProfileSnapshotV1(UnifiedRuntimeModel):
    schema_version: Literal["runtime-model-profile-snapshot.v1"] = Field(alias="schemaVersion")
    kind: ProfileKind
    profile_id: str = Field(alias="profileId")
    version: str
    config: dict[str, Any]
    content_hash: str = Field(alias="contentHash")
    source_content_hash: str | None = Field(default=None, alias="sourceContentHash")

    @field_validator("profile_id")
    @classmethod
    def _validate_profile_id(cls, value: str) -> str:
        return _require_identifier(value, "profileId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("config", mode="before")
    @classmethod
    def _normalize_config(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise UnifiedRuntimeContractError("runtime profile config must be a mapping")
        return _profile_safe_value(value)

    @field_validator("content_hash", "source_content_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        token = str(value).removeprefix("sha256:")
        return _require_sha256(token, info.field_name)

    @model_validator(mode="after")
    def _verify_content_hash(self) -> "RuntimeModelProfileSnapshotV1":
        expected = compute_runtime_model_profile_hash(
            kind=self.kind,
            profile_id=self.profile_id,
            version=self.version,
            config=self.config,
        )
        if self.content_hash != expected:
            raise UnifiedRuntimeContractError("contentHash does not match runtime profile content")
        return self

    def to_ref(self) -> RuntimeModelProfileRefV1:
        return RuntimeModelProfileRefV1(
            kind=self.kind,
            profileId=self.profile_id,
            version=self.version,
            contentHash=self.content_hash,
        )


def build_runtime_model_profile_snapshot(
    *,
    kind: ProfileKind,
    profile_id: str,
    version: str,
    config: Mapping[str, Any],
    source_content_hash: str | None = None,
) -> RuntimeModelProfileSnapshotV1:
    normalized_config = _profile_safe_value(config)
    return RuntimeModelProfileSnapshotV1(
        schemaVersion="runtime-model-profile-snapshot.v1",
        kind=kind,
        profileId=profile_id,
        version=version,
        config=normalized_config,
        contentHash=compute_runtime_model_profile_hash(
            kind=kind,
            profile_id=profile_id,
            version=version,
            config=normalized_config,
        ),
        sourceContentHash=source_content_hash,
    )


def snapshot_fee_profile(profile: FeeProfile) -> RuntimeModelProfileSnapshotV1:
    payload = profile.model_dump(
        by_alias=True,
        exclude={"profile_hash"},
        exclude_none=True,
        mode="json",
    )
    return build_runtime_model_profile_snapshot(
        kind="fee",
        profile_id=profile.fee_profile_id,
        version=profile.version,
        config=payload,
        source_content_hash=profile.profile_hash,
    )


def required_runtime_model_profile_refs(
    snapshots: Sequence[RuntimeModelProfileSnapshotV1],
) -> list[RuntimeModelProfileRefV1]:
    by_kind = {snapshot.kind: snapshot for snapshot in snapshots}
    required = {"fee", "cost", "fill", "execution"}
    if len(by_kind) != len(snapshots):
        raise UnifiedRuntimeContractError("runtime model snapshots must be unique by kind")
    missing = sorted(required - set(by_kind))
    if missing:
        raise UnifiedRuntimeContractError(
            f"missing required runtime model profile snapshots: {', '.join(missing)}"
        )
    return [by_kind[kind].to_ref() for kind in sorted(required)]
