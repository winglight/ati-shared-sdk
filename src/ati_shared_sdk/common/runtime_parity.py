"""U1E deterministic runner parity artifacts with explicit evidence levels."""

from __future__ import annotations

from typing import Any, Literal, Mapping

from pydantic import Field, field_validator, model_validator

from .effective_runtime_plan import EffectiveRuntimePlanV1, RuntimeEnvironment
from .schemas.unified_runtime import (
    RunManifestV1,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)

ParityLayer = Literal[
    "features",
    "signals",
    "riskDecisions",
    "orders",
    "fills",
    "positions",
    "pnl",
]
EvidenceLevel = Literal[
    "exact",
    "native_trace",
    "triggered_only",
    "aggregate_only",
    "projection",
    "missing",
]
REQUIRED_PARITY_LAYERS: tuple[ParityLayer, ...] = (
    "features",
    "signals",
    "riskDecisions",
    "orders",
    "fills",
    "positions",
    "pnl",
)


class RuntimeParityLayerEvidenceV1(UnifiedRuntimeModel):
    layer: ParityLayer
    evidence_level: EvidenceLevel = Field(alias="evidenceLevel")
    content_hash: str | None = Field(default=None, alias="contentHash")
    item_count: int | None = Field(default=None, alias="itemCount", ge=0)
    note: str | None = None

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        if value is None:
            return None
        return _require_sha256(value, "contentHash")

    @model_validator(mode="after")
    def _validate_evidence(self) -> "RuntimeParityLayerEvidenceV1":
        if self.evidence_level == "missing":
            if self.content_hash is not None or self.item_count is not None:
                raise UnifiedRuntimeContractError("missing evidence must not claim hash or item count")
        elif self.content_hash is None:
            raise UnifiedRuntimeContractError("non-missing evidence requires contentHash")
        return self


class RuntimeParityArtifactV1(UnifiedRuntimeModel):
    schema_version: Literal["runtime-parity-artifact.v1"] = Field(alias="schemaVersion")
    artifact_id: str = Field(alias="artifactId")
    run_manifest_id: str = Field(alias="runManifestId")
    run_manifest_hash: str = Field(alias="runManifestHash")
    effective_runtime_plan_id: str = Field(alias="effectiveRuntimePlanId")
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    runner_environment: RuntimeEnvironment = Field(alias="runnerEnvironment")
    layers: list[RuntimeParityLayerEvidenceV1] = Field(min_length=7, max_length=7)
    captured_at: str = Field(alias="capturedAt")
    artifact_hash: str | None = Field(default=None, alias="artifactHash")

    @field_validator("artifact_id", "run_manifest_id", "effective_runtime_plan_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "run_manifest_hash",
        "effective_runtime_plan_hash",
        "artifact_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        return _require_sha256(value, info.field_name)

    @field_validator("captured_at", mode="before")
    @classmethod
    def _normalize_captured_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_layers_and_hash(self) -> "RuntimeParityArtifactV1":
        layer_names = [item.layer for item in self.layers]
        if set(layer_names) != set(REQUIRED_PARITY_LAYERS) or len(layer_names) != len(set(layer_names)):
            raise UnifiedRuntimeContractError("parity artifact requires each canonical layer exactly once")
        if self.artifact_hash is not None and self.artifact_hash != self.compute_artifact_hash():
            raise UnifiedRuntimeContractError("artifactHash does not match canonical parity artifact")
        return self

    def compute_artifact_hash(self) -> str:
        return compute_runtime_contract_hash(
            self,
            exclude_root_fields={"capturedAt", "artifactHash"},
        )

    def with_computed_hash(self) -> "RuntimeParityArtifactV1":
        return self.model_copy(update={"artifact_hash": self.compute_artifact_hash()})


class RuntimeParityLayerDiffV1(UnifiedRuntimeModel):
    layer: ParityLayer
    status: Literal["MATCH", "BEHAVIOR_DIFF", "EVIDENCE_GAP"]
    reference_evidence_level: EvidenceLevel = Field(alias="referenceEvidenceLevel")
    candidate_evidence_level: EvidenceLevel = Field(alias="candidateEvidenceLevel")
    reference_hash: str | None = Field(default=None, alias="referenceHash")
    candidate_hash: str | None = Field(default=None, alias="candidateHash")


class RuntimeParityComparisonV1(UnifiedRuntimeModel):
    schema_version: Literal["runtime-parity-comparison.v1"] = Field(alias="schemaVersion")
    identity_matches: bool = Field(alias="identityMatches")
    comparable: bool
    behavior_matches: bool = Field(alias="behaviorMatches")
    layer_diffs: list[RuntimeParityLayerDiffV1] = Field(alias="layerDiffs")


def build_runtime_parity_artifact(
    *,
    artifact_id: str,
    run_manifest: RunManifestV1,
    effective_plan: EffectiveRuntimePlanV1,
    runner_environment: RuntimeEnvironment,
    layer_payloads: Mapping[ParityLayer, Any | None],
    evidence_levels: Mapping[ParityLayer, EvidenceLevel],
    captured_at: str,
    notes: Mapping[ParityLayer, str] | None = None,
) -> RuntimeParityArtifactV1:
    if run_manifest.manifest_hash is None or not run_manifest.verify_manifest_hash():
        raise UnifiedRuntimeContractError("parity artifact requires verified RunManifest hash")
    if effective_plan.plan_hash is None or not effective_plan.verify_plan_hash():
        raise UnifiedRuntimeContractError("parity artifact requires verified EffectiveRuntimePlan hash")
    if run_manifest.effective_runtime_plan_id != effective_plan.plan_id:
        raise UnifiedRuntimeContractError("RunManifest effective plan ID does not match")
    if run_manifest.effective_runtime_plan_hash != effective_plan.plan_hash:
        raise UnifiedRuntimeContractError("RunManifest effective plan hash does not match")
    if run_manifest.environment != runner_environment or effective_plan.environment != runner_environment:
        raise UnifiedRuntimeContractError("runner environment does not match manifest and effective plan")
    if set(layer_payloads) != set(REQUIRED_PARITY_LAYERS):
        raise UnifiedRuntimeContractError("layer payloads must declare every canonical parity layer")
    if set(evidence_levels) != set(REQUIRED_PARITY_LAYERS):
        raise UnifiedRuntimeContractError("evidence levels must declare every canonical parity layer")

    layers: list[RuntimeParityLayerEvidenceV1] = []
    for layer in REQUIRED_PARITY_LAYERS:
        payload = layer_payloads[layer]
        level = evidence_levels[layer]
        if level == "missing":
            if payload is not None:
                raise UnifiedRuntimeContractError(f"missing layer {layer} must not provide payload")
            content_hash = None
            item_count = None
        else:
            if payload is None:
                raise UnifiedRuntimeContractError(f"non-missing layer {layer} requires payload")
            content_hash = compute_runtime_contract_hash(payload)
            item_count = len(payload) if isinstance(payload, (list, tuple, dict)) else 1
        layers.append(
            RuntimeParityLayerEvidenceV1(
                layer=layer,
                evidenceLevel=level,
                contentHash=content_hash,
                itemCount=item_count,
                note=(notes or {}).get(layer),
            )
        )

    artifact = RuntimeParityArtifactV1(
        schemaVersion="runtime-parity-artifact.v1",
        artifactId=artifact_id,
        runManifestId=run_manifest.run_id,
        runManifestHash=run_manifest.manifest_hash,
        effectiveRuntimePlanId=effective_plan.plan_id,
        effectiveRuntimePlanHash=effective_plan.plan_hash,
        runnerEnvironment=runner_environment,
        layers=layers,
        capturedAt=captured_at,
    )
    return artifact.with_computed_hash()


def compare_runtime_parity_artifacts(
    reference: RuntimeParityArtifactV1,
    candidate: RuntimeParityArtifactV1,
) -> RuntimeParityComparisonV1:
    identity_matches = (
        reference.run_manifest_hash == candidate.run_manifest_hash
        and reference.effective_runtime_plan_hash == candidate.effective_runtime_plan_hash
    )
    reference_layers = {item.layer: item for item in reference.layers}
    candidate_layers = {item.layer: item for item in candidate.layers}
    diffs: list[RuntimeParityLayerDiffV1] = []
    for layer in REQUIRED_PARITY_LAYERS:
        left = reference_layers[layer]
        right = candidate_layers[layer]
        comparable = left.evidence_level in {"exact", "native_trace"} and right.evidence_level in {
            "exact",
            "native_trace",
        }
        status: Literal["MATCH", "BEHAVIOR_DIFF", "EVIDENCE_GAP"]
        if not comparable:
            status = "EVIDENCE_GAP"
        elif left.content_hash == right.content_hash:
            status = "MATCH"
        else:
            status = "BEHAVIOR_DIFF"
        diffs.append(
            RuntimeParityLayerDiffV1(
                layer=layer,
                status=status,
                referenceEvidenceLevel=left.evidence_level,
                candidateEvidenceLevel=right.evidence_level,
                referenceHash=left.content_hash,
                candidateHash=right.content_hash,
            )
        )
    fully_comparable = identity_matches and all(item.status != "EVIDENCE_GAP" for item in diffs)
    return RuntimeParityComparisonV1(
        schemaVersion="runtime-parity-comparison.v1",
        identityMatches=identity_matches,
        comparable=fully_comparable,
        behaviorMatches=(
            fully_comparable
            and all(item.status == "MATCH" for item in diffs)
        ),
        layerDiffs=diffs,
    )
