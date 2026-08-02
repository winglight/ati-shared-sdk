"""Deterministic U1C EffectiveRuntimePlan shadow compiler.

The compiler consumes only public, versioned identities and hashes.  It never
loads credentials, broker-native parameters, or runtime defaults, and its
output is not authoritative until a later canary approval.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .spec_layering import SpecOwnershipMigrationPreviewV1
from .schemas.unified_runtime import (
    InstrumentBindingSnapshotV1,
    InstrumentRefV1,
    MultiAssetDataPlanV2,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)

RuntimeEnvironment = Literal["research", "backtest", "simulation", "paper", "live", "replay"]
ProfileKind = Literal["fee", "cost", "fill", "execution"]
REQUIRED_POLICY_TYPES = {
    "strategy_risk",
    "account_risk",
    "asset_risk",
    "strategy_exit",
    "asset_exit",
    "account_execution",
    "execution_quality",
    "simulation_environment",
}


class VersionedPolicyRefV1(UnifiedRuntimeModel):
    policy_type: Literal[
        "strategy_risk",
        "account_risk",
        "asset_risk",
        "strategy_exit",
        "asset_exit",
        "account_execution",
        "execution_quality",
        "simulation_environment",
    ] = Field(alias="policyType")
    policy_id: str = Field(alias="policyId")
    version: str
    content_hash: str = Field(alias="contentHash")

    @field_validator("policy_id")
    @classmethod
    def _validate_policy_id(cls, value: str) -> str:
        return _require_identifier(value, "policyId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str:
        return _require_sha256(value, "contentHash")


class RuntimeModelProfileRefV1(UnifiedRuntimeModel):
    kind: ProfileKind
    profile_id: str = Field(alias="profileId")
    version: str
    content_hash: str = Field(alias="contentHash")

    @field_validator("profile_id")
    @classmethod
    def _validate_profile_id(cls, value: str) -> str:
        return _require_identifier(value, "profileId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str:
        return _require_sha256(value, "contentHash")


class EffectiveRuntimeSourceTraceV1(UnifiedRuntimeModel):
    path: str
    source_type: Literal[
        "workflow",
        "deployment_binding",
        "instrument_catalog",
        "instrument_binding",
        "policy_registry",
        "profile_registry",
        "workflow_spec_migration",
    ] = Field(alias="sourceType")
    source_id: str = Field(alias="sourceId")
    version: str
    content_hash: str = Field(alias="contentHash")

    @field_validator("path", "version")
    @classmethod
    def _validate_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator("source_id")
    @classmethod
    def _validate_source_id(cls, value: str) -> str:
        return _require_identifier(value, "sourceId")

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str:
        return _require_sha256(value, "contentHash")


class EffectiveInstrumentBindingV1(UnifiedRuntimeModel):
    instrument_id: str = Field(alias="instrumentId")
    instrument_ref_hash: str = Field(alias="instrumentRefHash")
    binding_snapshot_id: str = Field(alias="bindingSnapshotId")
    binding_snapshot_hash: str = Field(alias="bindingSnapshotHash")
    execution_target_id: str = Field(alias="executionTargetId")
    market_data_target_id: str = Field(alias="marketDataTargetId")
    adapter_id: str = Field(alias="adapterId")
    broker_symbol: str = Field(alias="brokerSymbol")
    native_instrument_id: str | None = Field(default=None, alias="nativeInstrumentId")
    metadata_version: int = Field(alias="metadataVersion", ge=1)
    capability_hash: str = Field(alias="capabilityHash")

    @field_validator(
        "instrument_id",
        "binding_snapshot_id",
        "execution_target_id",
        "market_data_target_id",
        "adapter_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "instrument_ref_hash",
        "binding_snapshot_hash",
        "capability_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str:
        return _require_sha256(value, info.field_name)


class EffectiveRuntimePlanCompileRequestV1(UnifiedRuntimeModel):
    schema_version: Literal["effective-runtime-plan-compile-request.v1"] = Field(alias="schemaVersion")
    plan_id: str = Field(alias="planId")
    environment: RuntimeEnvironment
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    strategy_spec_hash: str = Field(alias="strategySpecHash")
    deployment_id: str = Field(alias="deploymentId")
    account_id: str = Field(alias="accountId")
    deployment_binding_hash: str = Field(alias="deploymentBindingHash")
    instruments: list[InstrumentRefV1] = Field(min_length=1)
    binding_snapshots: list[InstrumentBindingSnapshotV1] = Field(alias="bindingSnapshots", min_length=1)
    policy_refs: list[VersionedPolicyRefV1] = Field(alias="policyRefs", min_length=1)
    profile_refs: list[RuntimeModelProfileRefV1] = Field(alias="profileRefs", min_length=4)
    spec_ownership_preview: SpecOwnershipMigrationPreviewV1 | None = Field(
        default=None, alias="specOwnershipPreview"
    )
    compiled_at: str = Field(alias="compiledAt")

    @field_validator("plan_id", "workflow_id", "deployment_id", "account_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("strategy_spec_hash", "deployment_binding_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str:
        return _require_sha256(value, info.field_name)

    @field_validator("compiled_at", mode="before")
    @classmethod
    def _normalize_compiled_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_spec_ownership_preview(self) -> "EffectiveRuntimePlanCompileRequestV1":
        preview = self.spec_ownership_preview
        if preview is None:
            return self
        if preview.status != "READY":
            raise UnifiedRuntimeContractError(
                "specOwnershipPreview must be READY before effective-plan compilation"
            )
        if not preview.verify_preview_hash():
            raise UnifiedRuntimeContractError("specOwnershipPreview hash is invalid")
        if (preview.workflow_id, preview.workflow_version) != (
            self.workflow_id,
            self.workflow_version,
        ):
            raise UnifiedRuntimeContractError(
                "specOwnershipPreview workflow identity must match compiler request"
            )
        return self


class EffectiveRuntimePlanV1(UnifiedRuntimeModel):
    schema_version: Literal["effective-runtime-plan.v1"] = Field(alias="schemaVersion")
    authority_mode: Literal["shadow"] = Field(alias="authorityMode")
    plan_id: str = Field(alias="planId")
    environment: RuntimeEnvironment
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    strategy_spec_hash: str = Field(alias="strategySpecHash")
    deployment_id: str = Field(alias="deploymentId")
    account_id: str = Field(alias="accountId")
    deployment_binding_hash: str = Field(alias="deploymentBindingHash")
    instrument_bindings: list[EffectiveInstrumentBindingV1] = Field(alias="instrumentBindings", min_length=1)
    policy_refs: list[VersionedPolicyRefV1] = Field(alias="policyRefs", min_length=1)
    profile_refs: list[RuntimeModelProfileRefV1] = Field(alias="profileRefs", min_length=4)
    spec_ownership_preview: SpecOwnershipMigrationPreviewV1 | None = Field(
        default=None, alias="specOwnershipPreview"
    )
    source_trace: list[EffectiveRuntimeSourceTraceV1] = Field(alias="sourceTrace", min_length=1)
    compiled_at: str = Field(alias="compiledAt")
    plan_hash: str | None = Field(default=None, alias="planHash")

    @field_validator("plan_id", "workflow_id", "deployment_id", "account_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("strategy_spec_hash", "deployment_binding_hash", "plan_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        if value is None:
            return None
        return _require_sha256(value, info.field_name)

    @field_validator("compiled_at", mode="before")
    @classmethod
    def _normalize_compiled_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _verify_declared_plan_hash(self) -> "EffectiveRuntimePlanV1":
        if self.spec_ownership_preview is not None:
            preview = self.spec_ownership_preview
            if preview.status != "READY" or not preview.verify_preview_hash():
                raise UnifiedRuntimeContractError(
                    "effective plan requires a READY, hash-valid specOwnershipPreview"
                )
            if (preview.workflow_id, preview.workflow_version) != (
                self.workflow_id,
                self.workflow_version,
            ):
                raise UnifiedRuntimeContractError(
                    "specOwnershipPreview workflow identity must match effective plan"
                )
        if self.plan_hash is not None and self.plan_hash != self.compute_plan_hash():
            raise UnifiedRuntimeContractError("planHash does not match canonical effective plan content")
        return self

    def compute_plan_hash(self) -> str:
        return compute_runtime_contract_hash(
            self,
            exclude_root_fields={"compiledAt", "planHash"},
        )

    def with_computed_hash(self) -> "EffectiveRuntimePlanV1":
        return self.model_copy(update={"plan_hash": self.compute_plan_hash()})

    def verify_plan_hash(self) -> bool:
        return self.plan_hash is not None and self.plan_hash == self.compute_plan_hash()


def validate_u2a_multi_asset_data_plan(
    data_plan: MultiAssetDataPlanV2,
    effective_plan: EffectiveRuntimePlanV1,
    instruments: list[InstrumentRefV1],
) -> MultiAssetDataPlanV2:
    """Fail closed unless a U2A data plan is fully bound by the effective plan."""

    instrument_refs: dict[str, InstrumentRefV1] = {}
    for instrument in instruments:
        if instrument.instrument_id in instrument_refs:
            raise UnifiedRuntimeContractError(
                f"duplicate InstrumentRef for instrumentId: {instrument.instrument_id}"
            )
        instrument_refs[instrument.instrument_id] = instrument

    bindings = {item.instrument_id: item for item in effective_plan.instrument_bindings}
    observation = set(data_plan.universe.observation_universe)
    missing_refs = sorted(observation - set(instrument_refs))
    if missing_refs:
        raise UnifiedRuntimeContractError(
            f"missing InstrumentRef for observation instrumentIds: {', '.join(missing_refs)}"
        )
    missing_bindings = sorted(observation - set(bindings))
    if missing_bindings:
        raise UnifiedRuntimeContractError(
            f"missing EffectiveRuntimePlan bindings for observation instrumentIds: {', '.join(missing_bindings)}"
        )

    for instrument_id in sorted(observation):
        instrument = instrument_refs[instrument_id]
        binding = bindings[instrument_id]
        if binding.instrument_ref_hash != compute_runtime_contract_hash(instrument):
            raise UnifiedRuntimeContractError(
                f"InstrumentRef hash does not match EffectiveRuntimePlan for {instrument_id}"
            )
        if binding.metadata_version != instrument.metadata_version:
            raise UnifiedRuntimeContractError(
                f"metadataVersion does not match EffectiveRuntimePlan for {instrument_id}"
            )
        if not binding.market_data_target_id:
            raise UnifiedRuntimeContractError(
                f"observation instrument {instrument_id} requires marketDataTargetId"
            )

    for execution_instrument in data_plan.universe.execution_universe:
        if not bindings[execution_instrument].execution_target_id:
            raise UnifiedRuntimeContractError(
                f"execution instrument {execution_instrument} requires executionTargetId"
            )
    return data_plan


def compile_effective_runtime_plan_shadow(
    request: EffectiveRuntimePlanCompileRequestV1,
) -> EffectiveRuntimePlanV1:
    """Compile a deterministic, non-authoritative plan from versioned inputs."""

    instruments: dict[str, InstrumentRefV1] = {}
    for instrument in request.instruments:
        if instrument.instrument_id in instruments:
            raise UnifiedRuntimeContractError(
                f"duplicate instrumentId in compiler input: {instrument.instrument_id}"
            )
        instruments[instrument.instrument_id] = instrument

    bindings: dict[str, InstrumentBindingSnapshotV1] = {}
    for binding in request.binding_snapshots:
        if binding.instrument_id in bindings:
            raise UnifiedRuntimeContractError(
                f"duplicate binding snapshot for instrumentId: {binding.instrument_id}"
            )
        if binding.instrument_id not in instruments:
            raise UnifiedRuntimeContractError(
                f"binding snapshot references undeclared instrumentId: {binding.instrument_id}"
            )
        if not binding.execution_target_id or not binding.market_data_target_id:
            raise UnifiedRuntimeContractError(
                f"instrument {binding.instrument_id} requires both executionTargetId and marketDataTargetId"
            )
        bindings[binding.instrument_id] = binding

    missing_bindings = sorted(set(instruments) - set(bindings))
    if missing_bindings:
        raise UnifiedRuntimeContractError(
            f"missing binding snapshots for instrumentIds: {', '.join(missing_bindings)}"
        )

    policy_keys = [(item.policy_type, item.policy_id) for item in request.policy_refs]
    if len(set(policy_keys)) != len(policy_keys):
        raise UnifiedRuntimeContractError("policyRefs must be unique by policyType and policyId")
    missing_policy_types = sorted(
        REQUIRED_POLICY_TYPES - {item.policy_type for item in request.policy_refs}
    )
    if missing_policy_types:
        raise UnifiedRuntimeContractError(
            f"missing required runtime policy refs: {', '.join(missing_policy_types)}"
        )
    if request.spec_ownership_preview is not None:
        preview_policy_types = set(request.spec_ownership_preview.required_policy_types)
        missing_preview_policies = sorted(
            preview_policy_types - {item.policy_type for item in request.policy_refs}
        )
        if missing_preview_policies:
            raise UnifiedRuntimeContractError(
                "missing policy refs required by spec ownership preview: "
                f"{', '.join(missing_preview_policies)}"
            )

    profiles = {item.kind: item for item in request.profile_refs}
    required_profile_kinds = {"fee", "cost", "fill", "execution"}
    if len(profiles) != len(request.profile_refs):
        raise UnifiedRuntimeContractError("profileRefs must contain at most one ref for each kind")
    missing_profiles = sorted(required_profile_kinds - set(profiles))
    if missing_profiles:
        raise UnifiedRuntimeContractError(
            f"missing required runtime profile refs: {', '.join(missing_profiles)}"
        )

    effective_bindings: list[EffectiveInstrumentBindingV1] = []
    source_trace: list[EffectiveRuntimeSourceTraceV1] = [
        EffectiveRuntimeSourceTraceV1(
            path="strategySpec",
            sourceType="workflow",
            sourceId=request.workflow_id,
            version=str(request.workflow_version),
            contentHash=request.strategy_spec_hash,
        ),
        EffectiveRuntimeSourceTraceV1(
            path="deploymentBinding",
            sourceType="deployment_binding",
            sourceId=request.deployment_id,
            version="1",
            contentHash=request.deployment_binding_hash,
        ),
    ]
    if request.spec_ownership_preview is not None:
        assert request.spec_ownership_preview.preview_hash is not None
        source_trace.append(
            EffectiveRuntimeSourceTraceV1(
                path="specOwnershipPreview",
                sourceType="workflow_spec_migration",
                sourceId=request.spec_ownership_preview.preview_id,
                version="1",
                contentHash=request.spec_ownership_preview.preview_hash,
            )
        )
    for instrument_id in sorted(instruments):
        instrument = instruments[instrument_id]
        binding = bindings[instrument_id]
        instrument_hash = compute_runtime_contract_hash(instrument)
        binding_hash = compute_runtime_contract_hash(binding)
        effective_bindings.append(
            EffectiveInstrumentBindingV1(
                instrumentId=instrument_id,
                instrumentRefHash=instrument_hash,
                bindingSnapshotId=binding.binding_id,
                bindingSnapshotHash=binding_hash,
                executionTargetId=binding.execution_target_id,
                marketDataTargetId=binding.market_data_target_id,
                adapterId=binding.adapter_id,
                brokerSymbol=binding.broker_symbol,
                nativeInstrumentId=binding.native_instrument_id,
                metadataVersion=binding.metadata_version,
                capabilityHash=binding.capability_hash,
            )
        )
        source_trace.extend(
            [
                EffectiveRuntimeSourceTraceV1(
                    path=f"instrumentBindings.{instrument_id}.instrumentRef",
                    sourceType="instrument_catalog",
                    sourceId=instrument_id,
                    version=str(instrument.metadata_version),
                    contentHash=instrument_hash,
                ),
                EffectiveRuntimeSourceTraceV1(
                    path=f"instrumentBindings.{instrument_id}.bindingSnapshot",
                    sourceType="instrument_binding",
                    sourceId=binding.binding_id,
                    version=str(binding.metadata_version),
                    contentHash=binding_hash,
                ),
            ]
        )

    policy_refs = sorted(request.policy_refs, key=lambda item: (item.policy_type, item.policy_id))
    profile_refs = [profiles[kind] for kind in sorted(required_profile_kinds)]
    for policy in policy_refs:
        source_trace.append(
            EffectiveRuntimeSourceTraceV1(
                path=f"policyRefs.{policy.policy_type}.{policy.policy_id}",
                sourceType="policy_registry",
                sourceId=policy.policy_id,
                version=policy.version,
                contentHash=policy.content_hash,
            )
        )
    for profile in profile_refs:
        source_trace.append(
            EffectiveRuntimeSourceTraceV1(
                path=f"profileRefs.{profile.kind}",
                sourceType="profile_registry",
                sourceId=profile.profile_id,
                version=profile.version,
                contentHash=profile.content_hash,
            )
        )

    plan = EffectiveRuntimePlanV1(
        schemaVersion="effective-runtime-plan.v1",
        authorityMode="shadow",
        planId=request.plan_id,
        environment=request.environment,
        workflowId=request.workflow_id,
        workflowVersion=request.workflow_version,
        strategySpecHash=request.strategy_spec_hash,
        deploymentId=request.deployment_id,
        accountId=request.account_id,
        deploymentBindingHash=request.deployment_binding_hash,
        instrumentBindings=effective_bindings,
        policyRefs=policy_refs,
        profileRefs=profile_refs,
        specOwnershipPreview=request.spec_ownership_preview,
        sourceTrace=source_trace,
        compiledAt=request.compiled_at,
    )
    return plan.with_computed_hash()
