"""Portable, fail-closed contract for ML StrategyPackage runtime payloads."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

_CONTENT_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


class MlStrategyPackageError(ValueError):
    """Raised when an ML package cannot be trusted or executed exactly."""


class MlPackagedArtifact(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    artifact_type: str = Field(alias="artifactType", min_length=1)
    schema_version: str = Field(alias="schemaVersion", min_length=1)
    content_hash: str = Field(alias="contentHash", min_length=64, max_length=71)
    payload: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_content_hash(self) -> "MlPackagedArtifact":
        normalized = self.content_hash.strip().lower()
        if not _CONTENT_HASH_RE.fullmatch(normalized):
            raise ValueError("ml_artifact_content_hash_invalid")
        self.content_hash = normalized.removeprefix("sha256:")
        if self.payload is not None:
            actual = hashlib.sha256(_canonical_json(self.payload)).hexdigest()
            if actual != self.content_hash:
                raise ValueError("ml_artifact_inline_payload_hash_mismatch")
        return self


class MlInferenceRuntimeManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-inference-runtime.v1"] = Field(
        default="ml-inference-runtime.v1", alias="schemaVersion"
    )
    runtime_id: Literal["ati-ml-inference-runtime"] = Field(alias="runtimeId")
    contract_version: Literal["ml-decision.v1"] = Field(alias="contractVersion")
    image_digest: str = Field(alias="imageDigest", min_length=71, max_length=71)
    supported_contracts: list[
        Literal["CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"]
    ] = Field(alias="supportedContracts", min_length=1)
    source_revision: str = Field(alias="sourceRevision", min_length=1)

    @model_validator(mode="after")
    def validate_image_digest(self) -> "MlInferenceRuntimeManifest":
        self.image_digest = self.image_digest.strip().lower()
        if not _IMAGE_DIGEST_RE.fullmatch(self.image_digest):
            raise ValueError("ml_runtime_image_digest_invalid")
        if len(set(self.supported_contracts)) != len(self.supported_contracts):
            raise ValueError("ml_runtime_supported_contracts_duplicate")
        return self


class MlUpstreamStrategySpecRef(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    strategy_id: str = Field(alias="strategyId", min_length=1)
    version: int = Field(gt=0)
    spec_hash: str = Field(alias="specHash", min_length=64, max_length=71)

    @model_validator(mode="after")
    def validate_spec_hash(self) -> "MlUpstreamStrategySpecRef":
        normalized = self.spec_hash.strip().lower()
        if not _CONTENT_HASH_RE.fullmatch(normalized):
            raise ValueError("ml_upstream_strategy_spec_hash_invalid")
        self.spec_hash = normalized.removeprefix("sha256:")
        return self


class MlStrategyReleaseManifest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-strategy-package-release.v1"] = Field(
        default="ml-strategy-package-release.v1", alias="schemaVersion"
    )
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1)
    research_run_id: str = Field(alias="researchRunId", min_length=1)
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(alias="decisionContract")
    research_track: Literal[
        "SUPERVISED_TABULAR", "SUPERVISED_SEQUENCE", "OFFLINE_RL"
    ] = Field(alias="researchTrack")
    strategy_package_hash: str = Field(
        alias="strategyPackageHash", min_length=64, max_length=71
    )
    released_by: str = Field(alias="releasedBy", min_length=1)
    released_at: str = Field(alias="releasedAt", min_length=1)

    @model_validator(mode="after")
    def validate_package_hash(self) -> "MlStrategyReleaseManifest":
        normalized = self.strategy_package_hash.strip().lower()
        if not _CONTENT_HASH_RE.fullmatch(normalized):
            raise ValueError("ml_strategy_package_release_hash_invalid")
        self.strategy_package_hash = normalized.removeprefix("sha256:")
        return self


class MlStrategyReleaseSignature(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    algorithm: Literal["HMAC-SHA256"] = "HMAC-SHA256"
    key_id: str = Field(alias="keyId", min_length=1)
    value: str = Field(pattern=r"^[0-9a-f]{64}$")


class MlStrategyRuntimeSpec(BaseModel):
    """Typed content stored under StrategyPackage manifest.runtimeSpecs.mlStrategy."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-strategy-runtime.v1"] = Field(
        default="ml-strategy-runtime.v1", alias="schemaVersion"
    )
    model_strategy_id: str = Field(alias="modelStrategyId", min_length=1)
    research_run_id: str = Field(alias="researchRunId", min_length=1)
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(alias="decisionContract")
    research_track: Literal[
        "SUPERVISED_TABULAR", "SUPERVISED_SEQUENCE", "OFFLINE_RL"
    ] = Field(alias="researchTrack")
    upstream_strategy_spec_ref: MlUpstreamStrategySpecRef | None = Field(
        default=None, alias="upstreamStrategySpecRef"
    )
    feature_graph: MlPackagedArtifact = Field(alias="featureGraph")
    decision_policy: MlPackagedArtifact = Field(alias="decisionPolicy")
    model_bundle: MlPackagedArtifact = Field(alias="modelBundle")
    parity_report: MlPackagedArtifact = Field(alias="parityReport")
    observation_report: MlPackagedArtifact = Field(alias="observationReport")
    runtime_manifest: MlInferenceRuntimeManifest = Field(alias="runtimeManifest")
    release_manifest: MlStrategyReleaseManifest | None = Field(
        default=None, alias="releaseManifest"
    )
    signature: MlStrategyReleaseSignature | None = None

    @model_validator(mode="after")
    def validate_contract_and_artifact_roles(self) -> "MlStrategyRuntimeSpec":
        expected_types = {
            "featureGraph": (self.feature_graph, "FeatureSetManifest.v1"),
            "decisionPolicy": (self.decision_policy, "DecisionPolicy.v1"),
            "modelBundle": (self.model_bundle, "ModelBundle.v1"),
            "parityReport": (self.parity_report, "FeatureParityReport.v1"),
            "observationReport": (self.observation_report, "ObservationReport.v1"),
        }
        for field_name, (artifact, expected_type) in expected_types.items():
            if artifact.artifact_type != expected_type:
                raise ValueError(f"ml_strategy_package_{field_name}_type_invalid")
        if self.decision_contract == "CANDIDATE_FILTER":
            if self.upstream_strategy_spec_ref is None:
                raise ValueError("ml_candidate_filter_upstream_strategy_required")
        elif self.upstream_strategy_spec_ref is not None:
            raise ValueError("ml_non_filter_upstream_strategy_forbidden")
        if self.decision_contract not in self.runtime_manifest.supported_contracts:
            raise ValueError("ml_runtime_does_not_support_decision_contract")
        policy = self.decision_policy.payload
        if policy is None or policy.get("decisionContract") != self.decision_contract:
            raise ValueError("ml_decision_policy_contract_mismatch")
        for artifact in (self.feature_graph, self.decision_policy, self.model_bundle):
            if artifact.payload is None:
                raise ValueError("ml_executable_artifact_inline_payload_required")
        if self.release_manifest is not None:
            if (
                self.release_manifest.model_strategy_id != self.model_strategy_id
                or self.release_manifest.research_run_id != self.research_run_id
                or self.release_manifest.decision_contract != self.decision_contract
                or self.release_manifest.research_track != self.research_track
            ):
                raise ValueError("ml_release_manifest_identity_mismatch")
        return self


def compute_ml_strategy_package_hash(spec: MlStrategyRuntimeSpec) -> str:
    payload = spec.model_dump(
        by_alias=True,
        mode="json",
        exclude={"release_manifest", "signature"},
    )
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def build_ml_release_signature_payload(manifest: MlStrategyReleaseManifest) -> bytes:
    return _canonical_json(manifest.model_dump(by_alias=True, mode="json"))


def sign_ml_release_manifest(
    manifest: MlStrategyReleaseManifest,
    *,
    key_id: str,
    secret: str,
) -> MlStrategyReleaseSignature:
    if not str(secret):
        raise MlStrategyPackageError("ml_package_signing_secret_required")
    digest = hmac.new(
        secret.encode("utf-8"),
        build_ml_release_signature_payload(manifest),
        hashlib.sha256,
    ).hexdigest()
    return MlStrategyReleaseSignature(keyId=key_id, value=digest)


def verify_ml_strategy_runtime_spec(
    value: Mapping[str, Any],
    *,
    key_id: str,
    secret: str,
    require_signature: bool = True,
) -> MlStrategyRuntimeSpec:
    try:
        spec = MlStrategyRuntimeSpec.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise MlStrategyPackageError(str(exc)) from exc
    actual_hash = compute_ml_strategy_package_hash(spec)
    manifest = spec.release_manifest
    signature = spec.signature
    if manifest is None or manifest.strategy_package_hash != actual_hash:
        raise MlStrategyPackageError("ml_strategy_package_hash_mismatch")
    if signature is None:
        if require_signature:
            raise MlStrategyPackageError("ml_strategy_package_signature_missing")
        return spec
    if signature.key_id != key_id:
        raise MlStrategyPackageError("ml_strategy_package_signature_key_mismatch")
    expected = sign_ml_release_manifest(manifest, key_id=key_id, secret=secret)
    if not hmac.compare_digest(expected.value, signature.value):
        raise MlStrategyPackageError("ml_strategy_package_signature_invalid")
    return spec


__all__ = [
    "MlInferenceRuntimeManifest",
    "MlPackagedArtifact",
    "MlStrategyPackageError",
    "MlStrategyReleaseManifest",
    "MlStrategyReleaseSignature",
    "MlStrategyRuntimeSpec",
    "MlUpstreamStrategySpecRef",
    "build_ml_release_signature_payload",
    "compute_ml_strategy_package_hash",
    "sign_ml_release_manifest",
    "verify_ml_strategy_runtime_spec",
]
